"""The hand-over from the two nodes that serve to the two made after them
(docs/runbooks/fastpath-deploy.md, "A flag the unit passes"), held to what was
reviewed. It is a text that a person follows on machines that serve, so a
sentence of it that changes changes what is done: each test holds the
sentences of one part, and what they stand on in the Go source, the
Terraform, the startup script and the apply workflow. None waits on a clock."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _fenced(runbook: str, mark: str) -> list[list[str]]:
    """The lines of each fenced bash block of the runbook that has the mark, as
    they are written: a shell runs each line as a command of its own."""
    blocks = re.findall(r"^ *```bash\n(.*?)^ *```$", runbook, re.MULTILINE | re.DOTALL)
    return [[line.strip() for line in block.splitlines()] for block in blocks if mark in block]


def test_the_hand_overs_ping_has_the_time_that_a_heartbeat_has() -> None:
    """The hand-over's gate pings an owner from each node that stays
    (docs/runbooks/fastpath-deploy.md, "A flag the unit passes"). A ping that
    is answered later than a front door waits for an owner shows a way that no
    heartbeat can take, so the command ends at that wait and says how it ended."""
    service = (ROOT / "fastpath" / "internal" / "service" / "service.go").read_text(encoding="utf-8")
    waits = re.search(r"OwnerWait: (\d+) \* time\.Millisecond,.*?PeerWait: (\d+) \* time\.Millisecond", service, re.DOTALL)
    assert waits and (waits.group(1), waits.group(2)) == ("500", "250")
    runbook = " ".join((ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8").split())
    gate = runbook[runbook.index("The two that stay reach each other and each node that is to go"):]
    gate = gate[: gate.index("The gate is made before each node that goes")]
    pings = re.findall(r"curl [^`]*?/owner/ping[^`]*", gate)
    assert pings == [
        "curl -sS -o /dev/null --max-time 0.5 -w '%{http_code}\\n' http://ADDRESS/owner/ping; echo \"exit=$?\" "], pings
    # And it is one line: a line's end between the format and the address would
    # make two commands of it, the first with no address to ask.
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    assert _fenced(whole, "/owner/ping; echo") == [[
        "curl -sS -o /dev/null --max-time 0.5 -w '%{http_code}\\n' http://ADDRESS/owner/ping; echo \"exit=$?\""]]
    assert "prints `204` and `exit=0`. The half second is what a front door waits for an owner (`OwnerWait`)" in runbook
    assert "in the quarter second that passing a call on is given (`PeerWait`)" in runbook
    # With neither way the front door answers `retry`, which the router sends once more, and
    # stops the stream for.
    assert ("with neither way the heartbeat is answered `retry`: the router sends it once more where its "
            "budget leaves the time, and a stream whose heartbeat is not accepted then is stopped.") in runbook
    frontdoor = (ROOT / "fastpath" / "internal" / "frontdoor" / "frontdoor.go").read_text(encoding="utf-8")
    assert frontdoor.count("\tif !ok {\n\t\treturn HeartbeatAnswer{Status: Retry}\n\t}\n") >= 1
    router = (ROOT / "src" / "trusted_router" / "services" / "fastpath_frontdoor.py").read_text(encoding="utf-8")
    assert "# with the deadline it grants, or why not. Retry stops the stream.\n" in router
    assert "HEARTBEAT_RESEND_AFTER_SECONDS = 0.25\nHEARTBEAT_RESEND_FLOOR_SECONDS = 0.1\n" in router
    # The half second is the whole of what a heartbeat's own call gives an owner, and the quarter
    # second the whole of what it gives a peer: neither is a part of its wait.
    peers = (ROOT / "fastpath" / "internal" / "frontdoor" / "peers.go").read_text(encoding="utf-8")
    beat = peers[peers.index("func (f *FrontDoor) heartbeatAt("):]
    beat = beat[: beat.index("\n}\n")]
    assert beat.count("\toctx, cancel, full := hop(hops, f.cfg.OwnerWait)\n") == 1
    assert beat.count("pctx, cancel, full := hop(hops, f.cfg.PeerWait)\n") == 1
    assert not re.search(r"(OwnerWait|PeerWait)\s*[-+*/]", beat)
    # Who pings whom, what each node is, and what is done where the gate does not hold.
    for sentence in (
        "On each of the two, of the other's address and of the address of each node of the pair that goes "
        "which still runs:",
        "Between the two that stay that is both directions, and not from a node that is about to go, which "
        "will not be there to pass a call on between them.",
        "So each of the two has its own way, and is not left to the other's.",
        "`\"Roles\"` in `fastpathctl node` has `owner`, `frontdoor` and the auditor member, as \"For each node "
        "replaced\", step 1, reads them of a new node.",
        "If it does not hold, stop where the hand-over stands: retire and remove nothing further, leave serving "
        "what serves, and leave off what is off.",
    ):
        assert runbook.count(sentence) == 1, sentence
    # A node of the pair that goes which answers neither of the two that stay
    # is not left with nothing to do: it is a forced exit, and the gate is made again.
    assert "If it fails from both, that node runs and answers nobody" in runbook
    assert "It is a forced exit: 3 for that machine alone" in runbook
    assert "Then the gate is made again, which has no ping of it now, before anything else is touched." in runbook


def test_a_machine_that_nobody_can_get_onto_is_switched_off_first() -> None:
    """A forced exit begins by stopping the unit, which takes a shell on the
    machine. A guest that is frozen or cut off gives none, and while its row
    says serving the routers still choose it. So the runbook has the way that
    needs nothing of the guest: the Compute API's stop first, then the
    balancer, then the row. And a machine that is off already is not started."""
    runbook = " ".join((ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8").split())
    step = runbook[runbook.index("3. Each of the pair that goes, one at a time"):]
    step = step[: step.index("4. Ten minutes after the last of the pair said `TERMINATED`")]
    unit, nobody, off, read = (step.index(text) for text in (
        "Stop its unit if it has one (`sudo systemctl stop fastpath`",
        "A machine that nobody can get onto has no unit that anybody can stop",
        "2. Switch the machine off, and see that it is:",
        "3. Only now, with nothing of it running, read what it left"))
    assert unit < nobody < off < read
    assert "`gcloud compute ssh` gets no shell on it. It needs none." in step
    assert "3.2 switches it off through the Compute API, which asks nothing of the guest" in step
    assert "and only `TERMINATED` says that it is off" in step
    assert ("For such a machine the order is 3.2 first, then the balancer's `UNHEALTHY` of it, or the backend "
            "without its group, and 24 s more, and then 3.3.") in step
    assert ("A machine that says `TERMINATED` already when it is first come to, which somebody or its host "
            "stopped, goes the same way from the `describe` of 3.2: it is not started, to be drained or for "
            "anything else.") in step
    # What a machine left is read by the two commands of a forced exit, and
    # the second is the one that waits for every lease: `node` exits 0 while
    # one that it handed off is still draining.
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = whole[whole.index("\n## A flag the unit passes\n"):]
    section = section[: section.index("\n## Turning the record comparer on\n")]
    assert _fenced(section, "leave ADDRESS") == [[
        "fastpathctl -database projects/P/instances/I/databases/D leave ADDRESS",
        "fastpathctl -database projects/P/instances/I/databases/D closed ADDRESS"]]
    # And the table that they may have written to is read whole, in pages
    # that go on from the last key: `<` from "" reads nothing, and says so
    # of a table with rows.
    pages = re.findall(r"^ *```sql\n(.*?)^ *```$", section, re.MULTILINE | re.DOTALL)
    assert [[line.strip() for line in page.splitlines()] for page in pages] == [[
        "SELECT authorization_id, reason, quarantined_at FROM tr_lease_quarantine",
        "WHERE authorization_id > @after ORDER BY authorization_id LIMIT 100"]]
    assert ("in pages on its primary key, from `\"\"` on, until one has fewer than a hundred rows:"
            in " ".join(section.split()))
    # The read is of what is there as its pages pass. The nodes that stay are not started anew for
    # the row that can still come untold, and the table is read again at the end and before anybody
    # is marked.
    flat = " ".join(section.split())
    for sentence in (
        "4. Ten minutes after the last of the pair said `TERMINATED`, by when a write that a process left "
        "behind is over, read the table from its beginning,",
        "A read is of the rows that are there as its pages pass: one that is written while they are read can "
        "be behind the key that a page has passed, and is not in it.",
        "This read is made for the rows that nobody was told of, which a node with the flag kept and did not "
        "say, where a node of the pair then finished the pack.",
        "Once the pair is off no node finishes a pack so.",
        "A node that stays tells of what it keeps, by its `settle_quarantined` or in the `untold` of its line, "
        "and where its process ends between the commit and that, the pass that comes to the pack again tells "
        "of it.",
        "One row can still come unsaid, after this read or behind it.",
        "A process that stays can hold work that it loaded while the pair still ran: a sweep reads a lease's "
        "packs once and works them in turn, each call under its deadline and the whole under none, and it "
        "says nothing when it ends.",
        "Where a node of the pair finished such a pack, and the process that stays keeps a settle of it "
        "afterwards and ends before it tells of it, nothing comes to that pack again.",
        "No wait shows that such work is over, and the nodes that stay are not started anew to end it: each "
        "such start would take a node that serves out and bring it back, for a row that changes nobody's "
        "balance while nobody is marked.",
        "The row stays in the table.",
        "The table is read from its beginning again at the end of 6, and once more before the first workspace "
        "is marked: nobody is marked before that read is made, whatever the text of the change that marks asks "
        "besides.",
    ):
        assert flat.count(sentence) == 1, sentence
    # No step starts a node that stays anew, by any command.
    assert "systemctl restart" not in section and "started anew, one at a time" not in flat
    # What that stands on: a lease's packs are read once for all their work, a sweep ends only
    # when its workers have, and its one line is of what a writer did, if it did anything.
    pending = (ROOT / "fastpath" / "internal" / "auditor" / "pending.go").read_text(encoding="utf-8")
    assert pending.count("\tpacks, _, err := p.cfg.Store.LoadWinners(ctx, lw.ref)\n") == 1
    assert pending.count("\tdefer w.wg.Wait()\n") == 1
    assert pending.count('\t\tif line := p.settles.take().line(); line != "" {\n') == 1
    # A settle that is kept is told of, by its alert or in the line's count of those held back.
    rows = (ROOT / "fastpath" / "internal" / "auditor" / "settlerows.go").read_text(encoding="utf-8")
    assert rows.count('\t\tif result.Reason != "" && !w.tell(s, result.Reason) {\n\t\t\tt.untold++\n\t\t}\n') == 1
    assert rows.count("\tw.alert(subject, AlertSettleQuarantined)\n") == 1
    # The last reads are `closed`, which waits for every lease, before each change of 5 and after
    # each removal, and the table once more after the last: `node` in their place passes a machine
    # that started anew, and no last read passes what it wrote.
    assert ("Just before each change is applied, the gate of 2 holds, each machine of the pair that is still "
            "there says `TERMINATED`, by the `describe` of 3, and `fastpathctl closed ADDRESS` exits 0 for it"
            ) in flat
    assert ("So after each removal, for that machine's address, `fastpathctl closed ADDRESS`, which changes "
            "nothing, exits 0: its row is still leaving, and it owns no lease of any epoch") in flat
    assert ("and then `leave` and `closed` as in 3, until `closed` exits 0, before the other instance is "
            "removed.") in flat
    assert ("Ten minutes after the last instance was removed, the table again from its beginning, as in 4, "
            "which is a read of what is there then, as every read of it is. Then the gate of 2 once more.") in flat
    hand_over = flat[flat.index("5. Remove the pair that went:"):]
    assert "fastpathctl node ADDRESS` exits 0" not in hand_over and "`node` exits 0 for it" not in hand_over
    # The waits that are not measured here are held as they are written: the route's 24 s after
    # the balancer's word, in each way that a machine is drained, and 19's hour before 20.
    assert ("1. Mark it leaving and wait for its leases, for the balancer to say `UNHEALTHY` and for 24 s "
            "more, as above.") in step
    assert ("wait for the balancer to say `UNHEALTHY` of it, or to have not its group, and for 24 s more, so "
            "that nothing is on its way to its edge, and go on.") in step
    assert ("So 19 is made first and alone, and 20 by a change of its own, only once 19 has passed the checks "
            "of \"For each node replaced\", step 1, and has served for an hour with nothing paged.") in flat
    # The stop of 3.2 is the Compute API's, and the one stop of a machine that the step has.
    assert step.count("gcloud compute instances stop NODE --zone=ZONE --project=quill-cloud-proxy") == 1
    assert step.count("gcloud compute instances start") == 0
    # The gate sends a machine that answers nobody there, by either way.
    assert ("by the last paragraphs of 3.1 (its unit is stopped, and the balancer waited for; a machine that "
            "nobody can get onto is switched off first), then 3.2 and 3.3.") in runbook
    # The commands that a person copies are held as they are written, each line a command of
    # its own: the address is the members' port and no other, what runs and what is installed
    # are two files, and the machine that is switched off is the one that is asked.
    assert _fenced(section, "value(networkInterfaces[0].networkIP)") == [[
        'echo "$(gcloud compute instances describe NODE --zone=ZONE --project=quill-cloud-proxy \\',
        "--format='value(networkInterfaces[0].networkIP)'):8080\""]]
    assert _fenced(section, "sha256sum") == [[
        "sudo sha256sum /proc/$(systemctl show fastpath -p MainPID --value)/exe /opt/fastpath/fastpath",
        "cat /opt/fastpath/release"]]
    assert _fenced(section, "instances stop NODE") == [[
        "gcloud compute instances stop NODE --zone=ZONE --project=quill-cloud-proxy",
        "gcloud compute instances describe NODE --zone=ZONE --project=quill-cloud-proxy --format='value(status)'"]]
    # And one node is finished before the next is come to.
    assert flat.count("`closed` exits 0 once the node owns no lease open or draining, of any of its epochs. "
                      "Until it does, the next node is not touched,") == 1


def test_the_gate_holds_a_node_that_stays_to_the_epoch_written_down_for_it() -> None:
    """No step of the hand-over starts a node that stays anew, so the gate
    holds each of them to the epoch that 1 wrote down, to the end: another
    epoch is a process that started, which no step asked for. Nothing is lost
    by that while nobody is marked, which the text says first and the code
    holds. A node that goes is watched the same way while it drains, since
    its unit starts a process that failed again. And a command that could not
    read decides nothing: only an answer that was read does."""
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = whole[whole.index("\n## A flag the unit passes\n"):whole.index("\n## Turning the record comparer on\n")]
    flat = " ".join(section.split())
    for sentence in (
        "**Nobody is marked until the hand-over has ended.** A node with the flag writes the rows of a settle "
        "only where the authorization was marked when it was admitted, and a node without the flag would "
        "finish a marked settle's pack with nothing written.",
        "So no workspace is marked while a node without the flag is there: the two settings that mark "
        "(`fastpath_settle_mark_workspaces` and `fastpath_settle_mark_percent`, `config.py`) move only once "
        "every auditor writes settles, which is once 6 below has ended.",
        "Until then no node settles a row, and all that a node with the flag writes that one without it does "
        "not is in `tr_lease_quarantine`, which changes nobody's balance.",
        "A node's epoch is new at every start of its process, so one that is the same later is of a process "
        "that never stopped.",
        "A command of `fastpathctl` exits 0 where what it asks is so, 3 where it read the store and it is not "
        "so, and 1 where it could not read.",
        "One that exits 1 has said nothing of the node: it is made again, and no step here is decided by it.",
        "Wherever this text says that a command does not exit 0, or that a machine does not say what was "
        "written down, that is of an answer that was read.",
        "2. The gate: the pair that stays serves, both of it, and nothing of it was touched. Of each, "
        "`fastpathctl node ADDRESS` says `\"State\": \"serving\"` and `\"Live\": true` at the epoch written "
        "down for it, the balancer says `HEALTHY`, and what its process runs is the release expected of it.",
        "The gate is made before each node that goes, before each change of 5, and once more at the end of 6.",
        "Write down when it stopped: the table is read then as 4 says of a stop.",
        "The hand-over goes on only from 1, once what failed is mended: what each node that serves says then "
        "is written down anew, and the gate is made of that.",
        # A node that goes is watched while it drains, and not only when the wait has ended.
        "While it is waited for, what `fastpathctl node ADDRESS` says is read each time, and not only how it "
        "exits: one that says `serving`, or another epoch than it was marked leaving at, started anew while it "
        "drained (a process that ends in a failure is started again by its unit five seconds later, and "
        "joins), and neither wait ends for it.",
        "This step begins again for it at once, with the signal.",
        "Then `fastpathctl node ADDRESS` still exits 0, at the epoch it was marked leaving at. One that says "
        "`serving`, or has another epoch, started anew at the end of the wait: this step begins again for it.",
        "(The balancer says `UNHEALTHY` of it for as long as the backend has its group, which is expected.)",
        # A stop, in 3 as much as later, leaves no row unread.
        "Wherever the hand-over stops, in 3 as much as later, the table is read all the same: ten minutes "
        "after it stopped, from its beginning as above, and each row is dealt with.",
        "A row that was written before the stop is read by nobody otherwise: a process that wrote it and lost "
        "the answer raised no page for it, and the pack may be finished since.",
        "That read is not the one that this step begins with.",
        "While a node of the pair still serves, it can finish a pack after it, so the table is read again, the "
        "same way, before whatever follows the stop begins, and this step's read and 6's stay owed, and are "
        "made when the hand-over goes on.",
    ):
        assert flat.count(sentence) == 1, sentence
    # Nothing still says that a node that stays is started, or held to an epoch that a start gave it.
    for gone in ("systemctl restart", "4's own restarts", "written down for it last", "each restart of 4",
                 "starts anew has a new epoch", "with both restarts", "with its restarts"):
        assert gone not in flat, gone
    # The order: who is marked, what is written down, the gate, the drain, the read and what a stop owes.
    order = [flat.index(text) for text in (
        "**Nobody is marked until the hand-over has ended.**",
        "1. Write down for each node of the four",
        "A command of `fastpathctl` exits 0 where what it asks is so",
        "2. The gate: the pair that stays serves",
        "Write down when it stopped",
        "While it is waited for, what `fastpathctl node ADDRESS` says is read each time",
        "4. Ten minutes after the last of the pair said `TERMINATED`",
        "One row can still come unsaid",
        "Wherever the hand-over stops, in 3 as much as later",
        "5. Remove the pair that went:")]
    assert order == sorted(order)
    # The wait of a drain is the one that every stop of a node has, by the same words, and its
    # 24 s are the longest that the balancer gives a request on its way to the edge.
    assert whole.count("then the authorize route's timeout (24 s) more.") == 1
    assert flat.count("Mark it leaving and wait for its leases, for the balancer to say `UNHEALTHY` and for 24 s more") == 1
    url_map = (ROOT / "infra" / "control_lb_url_map.tf").read_text(encoding="utf-8")
    assert {int(found) for found in re.findall(r"timeout \{\s*seconds = (\d+)", url_map)} == {24}
    # What that stands on. A start of the process is a join, and a join is the row's epoch and one more.
    membership = (ROOT / "fastpath" / "internal" / "store" / "membership.go").read_text(encoding="utf-8")
    assert membership.count("\t\t\tepoch = last + 1\n") == 1
    # What `node` prints as the epoch is the row's own, and what `closed` waits for is every
    # lease that is open or draining, where `node` waits for the open ones alone.
    assert membership.count("row.Columns(&out.State, &out.Epoch, &out.Roles, &heartbeat)") == 1
    assert len(re.findall(r'\[\]string\{"state", "epoch", "roles", "heartbeat_at"\}', membership)) == 1
    assert membership.count("WHERE owner_node = @node AND state IN ('open', 'draining')\n") == 1
    assert membership.count("WHERE owner_node = @node AND state = 'open'`") == 1
    # The three ways that a command of fastpathctl ends: it could not read, it read and it is
    # not so, and it is so.
    ctl = (ROOT / "fastpath" / "cmd" / "fastpathctl" / "main.go").read_text(encoding="utf-8")
    assert ctl.count("\nconst notDone = 3\n") == 1
    asked = ctl[ctl.index('\tcase "node", "closed":\n'):]
    asked = asked[: asked.index("\n\tcase ")]
    assert asked.count("\t\tst, err := s.NodeStatus(ctx, workspace)\n\t\tif err != nil {\n\t\t\treturn 1, err\n\t\t}\n") == 1
    assert asked.count("\t\tdone, why := st.Done()\n\t\tif command == \"closed\" {\n\t\t\tdone, why = st.Closed()\n\t\t}\n") == 1
    assert asked.count("\t\tif !done {\n\t\t\tcode = notDone\n\t\t}") == 1
    left = ctl[ctl.index('\tcase "leave":\n'):ctl.index('\tcase "node", "closed":\n')]
    assert left.count("\t\tif err != nil {\n\t\t\treturn 1, err\n\t\t}\n") == 1
    assert left.count("\t\tif !found {\n\t\t\tcode = notDone\n\t\t}\n") == 1
    # The balancer asks the edge's port, which is not the members'.
    backend = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    check = backend[backend.index('resource "google_compute_health_check" "fastpath_edge"'):]
    check = check[: check.index("\n}\n")]
    assert re.search(r"http_health_check \{\s+port\s+= local\.fastpath_edge_port\s", check)
    terraform = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert re.findall(r"^  fastpath_edge_port\s+= (\d+)$", terraform, re.MULTILINE) == ["8081"]
    assert "known by, 8080 (8081 is its edge's, which has no row)" in flat
    # And a process that ends in a failure is started again by its unit, five seconds later.
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert script.count("\nRestart=on-failure\nRestartSec=5\n") == 1
    # Who is marked. A node with the flag settles only a row that is open and was marked when it
    # was admitted, and says of one that was not that it is not its own to settle.
    writer = (ROOT / "fastpath" / "internal" / "store" / "settlewrite.go").read_text(encoding="utf-8")
    assert writer.count("WHERE a.authorization_id IN UNNEST(@ids) AND a.settled = false AND a.lease_mark IS NOT NULL") == 1
    assert writer.count("\t\tcase !got.marked && w.Unwritable != QuarantineNotItsRow:\n\t\t\tresult.Done = SettleUnmarked\n") == 1
    # What it writes besides is in the one table: no other is written where nothing is claimed.
    written = set(re.findall(r'spanner\.(?:InsertMap|UpdateMap|Delete|InsertOrUpdateMap)\("(\w+)"', writer))
    assert written == {"tr_lease_quarantine", "tr_generation", "tr_operational_analytics_outbox", "tr_analytics_outbox"}
    rows = writer[writer.index("func (r *SettleRows) mutations(now time.Time) []*spanner.Mutation {\n"):]
    rows = rows[: rows.index("\n}\n")]
    assert set(re.findall(r'spanner\.\w+\("(\w+)"', rows)) == written - {"tr_lease_quarantine"}
    # Nobody is marked by default, and the settings say when they move.
    config = (ROOT / "src" / "trusted_router" / "config.py").read_text(encoding="utf-8")
    assert config.count('    fastpath_settle_mark_workspaces: str = ""\n'
                        "    fastpath_settle_mark_percent: int = Field(default=0, ge=0, le=100)\n") == 1
    assert config.count("    fastpath_marked_settles: bool = False\n") == 1
    comment = " ".join(line.strip().lstrip("#").strip() for line in config.splitlines() if line.strip().startswith("#"))
    assert comment.count("and neither moves without fastpath_marked_settles. They move only once every node runs the "
                         "release that reads the policy's members, since an older one refuses the whole policy, and "
                         "every auditor the one that writes settles, with its switch on.") == 1
    # No deploy script marks anybody: the change that marks is one of its own.
    for deploy in sorted((ROOT / "scripts" / "deploy").glob("*.sh")):
        text = deploy.read_text(encoding="utf-8")
        assert "TR_FASTPATH_SETTLE_MARK" not in text and "TR_FASTPATH_MARKED_SETTLES" not in text, deploy.name


def test_a_machine_that_ran_and_left_again_is_found_by_its_epoch() -> None:
    """`closed` says that a machine owns nothing and is leaving, at whatever
    epoch: one that somebody started and that left again with nothing open is
    closed. It ran beside the nodes that stay all the same, so its last epoch
    is written down when it goes, and read again before each change and after
    each removal. Another epoch has the table read again once it is closed."""
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    section = whole[whole.index("\n## A flag the unit passes\n"):whole.index("\n## Turning the record comparer on\n")]
    flat = " ".join(section.split())
    for sentence in (
        "Once it does, write down the `\"Epoch\"` that `fastpathctl node ADDRESS` says of it. The machine is "
        "off, so that is the last epoch that it had, and a row that says another later is of a process that "
        "ran since, however it left.",
        "and `fastpathctl closed ADDRESS` exits 0 for it (an address that never had a row is as in 3), and "
        "`fastpathctl node ADDRESS` says of it the epoch that 3.3 wrote down last.",
        "A machine that runs, or whose `closed` exits 3, or whose epoch is another, was started by "
        "somebody and joined anew, and nothing more is removed until it is closed.",
        "`closed` does not show it alone: a machine that was started and left again with nothing open is "
        "closed, at another epoch.",
        "so `leave` marks its row at whatever epoch that start gave it, `closed` is waited for, and that "
        "epoch is written down. Either way the table is read again after it, as 4 says.",
        "`fastpathctl node ADDRESS`, which changes nothing either, then says the epoch that 3.3 wrote down "
        "last.",
        "One that exits 3 is a machine that joined again.",
        "One that says another ran between the last check and its removal, whatever `closed` says of it, "
        "beside the nodes that stay: the read that follows is of what it left as well.",
        "A machine of the pair that the gate of 2, or 5, or 6 finds to have run since (it runs, its `closed` "
        "exits 3, or its row has another epoch than 3.3 wrote down) was once more a process beside the nodes "
        "that stay: when it is closed again, this step's read is made again, ten minutes after it was last "
        "seen to say `TERMINATED`.",
        # The gate asks it of every machine that is off, each time, and such a machine goes on through 3.
        "Another case goes on the same way.",
        "Everything holds of the two that stay, and a machine that 3 has switched off is not as 3 left it: it "
        "does not say `TERMINATED`, by the `describe` of 3.2, or `fastpathctl node ADDRESS` says of it another "
        "epoch than 3.3 wrote down last.",
        "The gate asks both of each such machine that is still there, every time that it is made; one that 5 "
        "has removed is 6's to read.",
        "One that is not as 3 left it goes through 3 again, from 3.1 if it runs and from 3.3 if it is off, "
        "and then the gate is made again before anything else is touched.",
        # Whatever sent a machine through 3.3 again, the table is read again after it.
        "Where 3.3 is made of a machine a second time, whatever sent it here again (the gate of 2, or 5, or "
        "6), a process of it ran after it was first off.",
        "That process ran beside the nodes that stay: once this machine is closed, and ten minutes after it "
        "was last seen to say `TERMINATED`, the table is read again as 4 reads it.",
    ):
        assert flat.count(sentence) == 1, sentence
    # Nothing still says that only 5 and 6 find such a machine.
    assert "that 5 or 6 finds to have run since" not in flat
    # The epoch is written down in 3.3, after `closed`, and read in 5 and in 6.
    order = [flat.index(text) for text in (
        "3. Only now, with nothing of it running, read what it left",
        "Once it does, write down the `\"Epoch\"`",
        "4. Ten minutes after the last of the pair said `TERMINATED`",
        "says of it the epoch that 3.3 wrote down last.",
        "6. Once an instance is gone nothing of it can start again",
        "then says the epoch that 3.3 wrote down last.")]
    assert order == sorted(order)
    # What that stands on: whether a node is closed is said of its state and its leases, and of no epoch.
    membership = (ROOT / "fastpath" / "internal" / "store" / "membership.go").read_text(encoding="utf-8")
    closed = membership[membership.index("func (n NodeStatus) Closed() (bool, []string) {"):]
    closed = closed[: closed.index("\n}\n")]
    assert "Epoch" not in closed and "n.State != Leaving" in closed and "n.Unclosed" in closed
    # And the row's epoch is what `node` prints of it.
    status = membership[membership.index("type NodeStatus struct {"):]
    assert "\tEpoch int64\n" in status[: status.index("\n}\n")]


def test_no_run_of_an_earlier_commit_undoes_a_removal_by_hand() -> None:
    """The apply workflow refuses a plan that deletes, so an instance is removed
    by a person's apply, which the workflow's one-at-a-time rule does not hold.
    A run of a commit that still has the machine's entry, and that plans after
    the removal, would make the machine again: it would join and serve at an
    address that no later read looks at. No list of runs is read to rule that
    out: each run asks, after each plan and before its apply, whether main
    still has what its commit has, and the removal's change is on main first."""
    section = (ROOT / "docs/runbooks/fastpath-deploy.md").read_text(encoding="utf-8")
    section = section[section.index("\n## A flag the unit passes\n"):section.index("\n## Turning the record comparer on\n")]
    flat = " ".join(section.split())
    for sentence in (
        "A removal is by hand because the apply workflow refuses a plan that deletes, and it is applied only "
        "once its change is on main.",
        "A run of that workflow applies the commit that it was started for, and one of an earlier commit has "
        "the machine's entry still: a plan that it made after the machine was removed would make the machine "
        "again, and its group, and that machine would join and serve, at an address that 6 does not read.",
        "No such plan is applied, and no list of runs is read to see it.",
        "Each run asks, after each plan that it makes and before it applies that plan, whether main still has "
        "under `infra/` what its own commit has (`scripts/deploy/check_apply_is_of_main.py`), and does not "
        "apply that plan if not.",
        "(A run that it refuses starts no other run, and says what a person does: `infra/README.md`. A later "
        "plan of main, with the removal's change, deletes until the removal is made and is refused for it, and "
        "changes nothing of the machine after.)",
        # What is removed is what the state has, and gone is seen of every removal.
        "Before a removal's change is merged, Terraform's state has its machine and its group: from a checkout "
        "of main, `terraform -chdir=infra state list` names `google_compute_instance.fastpath_node[\"NODE\"]` "
        "and `google_compute_instance_group.fastpath_edge[\"NODE\"]`. And Compute has the group, whose name "
        "this prints:",
        "One of the two that the state lacks, or a group that Compute lacks, is a state that no step here "
        "names (2).",
        "A removal's apply, one that ended with no error as much as one that failed, has removed its instance "
        "or has not, which the same `describe` says (no such instance, or `TERMINATED` still), and Compute "
        "says of its group, by the `describe` above, that it was not found.",
        "For one that is gone, with its group, go on to 6.",
        "One that an apply that failed left is still to be removed: make this step's checks again before the "
        "change is applied again.",
        "A machine that is there still after an apply that ended with no error is a state that no step here "
        "names (2), and the hand-over stops.",
        # A group alone is never mended by putting its machine back.
        "A group that Compute still has when its machine is gone is another case, and nothing is reverted for "
        "it: a revert has the machine's entry, and its apply would make the machine again, and start it.",
        "The group has no machine, and no backend by the list that was read just before the removal, and it "
        "serves nothing: go on to 6 for the machine.",
        "The group goes afterwards, by a change of its own, reviewed as one.",
        # What the removal deletes is read from its own plan, with the state locked.
        "The removal is one `terraform apply`, from a checkout of main, and its plan is read before it is "
        "approved.",
        "From its plan until it ends that apply holds the state's lock, which every plan and apply of the "
        "workflow takes as well, so no other apply makes or writes down anything in between.",
        "One that cannot take the lock does not wait for it: Terraform waits for a lock only as long as it is "
        "told to, and neither the workflow nor this step tells it, so the command that wanted the lock fails "
        "at once.",
        # Which command of a run it was says what the run had done by then.
        "A run of the workflow takes the lock anew for each plan and each apply that it makes.",
        "One that failed at its first plan made none, came to none of its checks and applied nothing.",
        "One that failed later had a plan that its checks let through, and where it planned a second time it "
        "had applied a part of the first: what it applied was of main as main was then, and what it left is "
        "still to apply.",
        "Either way, once the removal has ended, see whether a run of main as it is now has applied or waits, "
        "and if none has, start main's own run again, as `infra/README.md` says.",
        "A hand apply that failed so is made again, with a new plan, when the run that has the lock has ended.",
        "A lock that no apply holds any more is a state that no step here names (2), and it is not forced "
        "from this text.",
        "With the plan shown, Compute is asked once more for the machine's group, by the `describe` above, "
        "and the machine is asked once more what this step asked just before the change: it says "
        "`TERMINATED`, `fastpathctl closed ADDRESS` exits 0 for it, and `fastpathctl node ADDRESS` says the "
        "epoch that 3.3 wrote down last.",
        "One that does not was started since: its plan is not approved, and it goes through 3 again, as above.",
        "The lock keeps other applies out, and no start of the machine.",
        "One that is started after these reads is deleted as it runs, which is a forced exit of it (\"A forced "
        "exit\"), and 6 reads what it left.",
        "The plan deletes the machine (`google_compute_instance.fastpath_node[\"NODE\"]`) and its group "
        "(`google_compute_instance_group.fastpath_edge[\"NODE\"]`), the group unless an apply of this removal "
        "that failed has deleted it already, and it deletes or replaces nothing else.",
        "A plan that is otherwise is not approved: the state is not as this step read it before the merge, "
        "which is a state that no step here names (2), and the removal's change is reverted on main as below.",
        "The removal's change is on main before the removal, so every plan that a run of an earlier commit "
        "makes after the removal is refused, whenever that run began and however often it is started again, "
        "and a plan that was made before the removal has nothing of the machine to make.",
        "The same keeps what 5's first change did: once that is on main, no run of an earlier commit gives the "
        "backend a group that it took.",
        # The check was on main before any later node was: the change that made 19 is merged onto it.
        "That check was on main before the change that made 19, which is merged onto it "
        "(`tests/test_fastpath_p1.py` holds that the map names a node beyond 17 and 18 only where the workflow "
        "asks that first), so a run of any commit that names 19 or 20 asks it.",
        "A commit from before that check that names 17 or 18 has the guard against deletions and names no "
        "later node.",
        "Those two are removed only once later nodes serve in their place, and while a later node is there "
        "such a commit's plan deletes it and is refused.",
        # The backend's list is read before a removal, whichever way its group came back.
        "Just before a removal is applied, the backend's own list, by the `describe` of 3.1, has moreover no "
        "group of its machine: Terraform deletes a group before it changes the backend, and Compute refuses to "
        "delete a group that a backend has.",
        "A machine whose group the backend has is not removed.",
        "Its removal's change, if that is on main, is reverted, and its group leaves the backend first, by a "
        "change made as 5's first is made, which the workflow applies.",
        # A removal that is on main is finished whatever the gate says then.
        "One thing is finished first: a removal whose change is on main already (5).",
        "One removal does not wait for the gate: that whose change is on main already when the gate fails.",
        "While main lacks the entry of a machine that is there, every apply's plan deletes and the workflow "
        "refuses it, so nothing can be mended, forward or back, before that machine is gone.",
        "It is off and closed, which this step's other checks ask again before the apply, and nothing that "
        "serves goes with it.",
        "So that removal is completed and 6's reads of its machine are made, without the gate, and the hand-over "
        "stops then as 2 says.",
        "A removal that one of those checks refuses is not made: its change is reverted on main, by a change of "
        "its own, whose plan deletes nothing, and its machine is again one of the pair that is still there.",
        # What this text does not mend.
        "And a state that no step here names, as a second fault that comes while the first is mended can leave, "
        "is not mended from this text: the hand-over stays stopped, what serves goes on serving, and what "
        "follows is a change of its own, reviewed as one.",
        # Every node of the map is in two inventories of another test.
        "A change that puts a node into the map or takes one out changes with it the two inventories of "
        "`tests/test_fastpath_edge_decide_cache_wait.py`, of each node's wait and of its zone and size, which "
        "name every node of the map.",
    ):
        assert sentence in flat, sentence
    # The test that the sentence names is there.
    assert "\ndef test_a_node_is_added_only_where_a_run_asks_first_whether_it_is_of_main() -> None:\n" in (
        ROOT / "tests" / "test_fastpath_p1.py").read_text(encoding="utf-8")
    # The two things that the state is asked for are read by one command each, as they are written.
    assert _fenced(section, "instance-groups unmanaged describe NODE-edge") == [[
        "gcloud compute instance-groups unmanaged describe NODE-edge --zone=ZONE \\",
        "--project=quill-cloud-proxy --format='value(name)'"]]
    # No step has a person read GitHub's lists of runs, whose answers are of different moments.
    assert "gh run list" not in section and "is started again:" not in flat and "is left from before" not in flat
    # The two inventories, and no other line of that file names a node: a change of the map
    # that changes them leaves its other tests as they are.
    inventories = (ROOT / "tests/test_fastpath_edge_decide_cache_wait.py").read_text(encoding="utf-8")
    assert inventories.count("    assert waits == {") == 1 and inventories.count("    assert placed == {") == 1
    named = [number for number, line in enumerate(inventories.splitlines(), 1) if re.search(r"tr-fastpath-\d", line)]
    held = [
        number for number, line in enumerate(inventories.splitlines(), 1)
        if re.fullmatch(r'        "tr-fastpath-\d+": .+,', line)
    ]
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    nodes = tf[tf.index('resource "google_compute_instance" "fastpath_node"'):]
    nodes = re.findall(r'^\s*"(tr-fastpath-\d+)"\s*=\s*\{', nodes[: nodes.index("\n}\n")], re.MULTILINE)
    assert nodes and named == held and len(held) == len(nodes)
    numbers = re.findall(r"^    assert waits == .+ for number in \(([\d, ]+)\)\}$", inventories, re.MULTILINE)
    assert [[f"tr-fastpath-{number}" for number in found.split(", ")] for found in numbers] == [nodes]
    # What the paragraph rests on. The check is one of the guards that every plan passes: it
    # is asked inside guard_plan, first of its guards, and guard_plan is called
    # on a line of its own right before each apply, after the plan that the apply is of.
    workflow = (ROOT / ".github/workflows/infra-apply.yml").read_text(encoding="utf-8")
    guard = workflow[workflow.index("guard_plan() {\n"):]
    guard = guard[: guard.index("\n          }\n")]
    deletions = "terraform -chdir=src/infra show -json tfplan | python3 src/scripts/deploy/check_terraform_plan.py"
    of_main = 'python3 src/scripts/deploy/check_apply_is_of_main.py src "$GITHUB_REPOSITORY"'
    commands = [line.strip() for line in guard.splitlines()[1:] if line.strip() and not line.strip().startswith("#")]
    assert commands.count(of_main) == 1 and workflow.count(of_main) == 1
    # In no other form either: a call that is not this one ends the run before any guard is asked.
    called = [line for line in workflow.splitlines() if not line.strip().startswith("#")]
    assert sum("check_apply_is_of_main" in line for line in called) == 1
    # First, so that a run of an earlier commit is refused for that, with its words for a person,
    # whatever else its plan would be refused for.
    assert commands.index(of_main) == 0 and commands[1] == deletions
    order = re.findall(
        r"^ *(?:run: )?(guard_plan$|terraform -chdir=src/infra plan -out=tfplan$|terraform -chdir=src/infra apply tfplan\b)",
        workflow, re.MULTILINE,
    )
    assert order == [
        "terraform -chdir=src/infra plan -out=tfplan", "guard_plan", "terraform -chdir=src/infra apply tfplan",
        "terraform -chdir=src/infra plan -out=tfplan", "guard_plan", "terraform -chdir=src/infra apply tfplan",
    ], order
    # What the check compares is the root that the map and the backend are in.
    check = (ROOT / "scripts" / "deploy" / "check_apply_is_of_main.py").read_text(encoding="utf-8")
    assert 'PATHS = ("infra", "sites/token-exchange/markets.json")' in check
    assert (ROOT / "infra" / "fastpath.tf").is_file() and (ROOT / "infra" / "fastpath_edge_backend.tf").is_file()
    # And a refusal starts no run: all that the check runs is git, and what a person does is
    # in the words that it prints, of this workflow.
    assert 'WORKFLOW = "infra-apply.yml"' in check and check.count("subprocess.run(") == 1
    assert '["git", "-C", checkout, *args]' in check
    assert "workflow_dispatch" not in check and '"--ref"' not in check and '"gh"' not in check
    # Every plan and apply of the workflow is of the one state that the removal's is of: none
    # chooses another workspace of Terraform's.
    assert "TF_WORKSPACE" not in workflow and not re.search(r"terraform\b.*\bworkspace\b", workflow)
    # Applies of main are one group that cancels nothing in progress, a change under infra/
    # starts one, and an apply is of main only.
    assert re.findall(r"^concurrency:\n  group: (.+)\n  cancel-in-progress: (\w+)$", workflow, re.MULTILINE) == [(
        "${{ github.event_name == 'pull_request' && format('infra-validate-{0}', github.event.pull_request.number)"
        " || 'infra-apply' }}", "false")]
    assert not re.search(r"^\s+concurrency:", workflow, re.MULTILINE)
    push = workflow[workflow.index("\n  push:\n"):workflow.index("\n  workflow_dispatch:\n")]
    assert re.findall(r"^      - (.+)$", push, re.MULTILINE)[:2] == ["main", '"infra/**"']
    applies = [line.strip() for line in workflow.splitlines() if "inputs.operation == 'terraform'" in line]
    assert applies == [
        "if: ${{ github.repository == 'Lore-Hex/quill-router' && github.ref == 'refs/heads/main' && "
        "(github.event_name == 'push' || (github.event_name == 'workflow_dispatch' && "
        "inputs.operation == 'terraform')) }}"]


def test_a_removals_plan_is_read_with_the_state_locked() -> None:
    """A removal deletes only what Terraform's state has, and what the state
    has is seen for certain only in the removal's own plan: from that plan
    until the apply ends the state is locked, and the workflow's plans and
    applies take the same lock. So the state is of a backend that locks, and
    nothing of the workflow turns the lock off. Nothing of it tells Terraform
    to wait for a lock either, so a command of a run that finds it held fails
    at once, as the runbook says: the operating instructions say what is
    done then."""
    backend = (ROOT / "infra" / "backend.tf").read_text(encoding="utf-8")
    assert re.findall(r'^\s*backend "(\w+)" \{$', backend, re.MULTILINE) == ["gcs"]
    workflow = (ROOT / ".github" / "workflows" / "infra-apply.yml").read_text(encoding="utf-8")
    commands = [line.strip() for line in workflow.splitlines()
                if re.search(r"\bterraform -chdir=src/infra (plan|apply)\b", line)]
    assert len(commands) == 4 and all(not line.startswith("#") for line in commands)
    assert "-lock" not in workflow and "force-unlock" not in workflow
    readme = " ".join((ROOT / "infra" / "README.md").read_text(encoding="utf-8").split())
    for sentence in (
        "When what stopped it is over, see whether a run of main as it is now has applied or waits. If none "
        "has, start main's own run again, as above.",
        "A run that this check refuses starts no other run, and neither does one that could not read main: "
        "each ends as failed, and says what a person does.",
        "What main has at these paths is applied by main's own run, the run of this workflow that the push of "
        "main's newest commit that changed them started.",
    ):
        assert readme.count(sentence) == 1, sentence
    # The two resources that a removal's plan names are the ones that the Terraform has.
    assert 'resource "google_compute_instance" "fastpath_node" {' in (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    assert ('resource "google_compute_instance_group" "fastpath_edge" {\n  for_each = google_compute_instance.fastpath_node\n'
            in (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8"))


def _section() -> str:
    whole = (ROOT / "docs" / "runbooks" / "fastpath-deploy.md").read_text(encoding="utf-8")
    return whole[whole.index("\n## A flag the unit passes\n"):whole.index("\n## Turning the record comparer on\n")]


def test_a_new_node_goes_back_by_being_taken_out_of_service() -> None:
    """The hand-over is forward: 17 and 18 go. Before either is touched, a new
    node that fails is taken out of service and switched off, by the steps
    that take any machine out, and nothing is deleted: no machine but 17 and
    18 is removed by this text, and no Terraform is changed in a hurry. What
    follows for the new node is a change of its own, reviewed as one."""
    flat = " ".join(_section().split())
    for sentence in (
        "A new node goes back by being taken out of service, and nothing else is undone.",
        "A 19 or 20 that fails, in its checks or after them, while 17 and 18 are untouched, goes through 1 and 3 "
        "below, that machine alone: what `fastpathctl node` says of it is written down, it is marked leaving and "
        "drained, or is a forced exit, it is switched off, and what it left is read.",
        "No gate is waited for: 17 and 18 served before it and serve after it.",
        "Ten minutes after it said `TERMINATED` the table is read as 4 reads it, and each row is dealt with.",
        "17 and 18 write no row of the table, and a new node that stays while the other goes back serves on "
        "beside them: a row that it writes after this read is read when it goes back too, or by 4 when the "
        "hand-over comes to it.",
        "The machine stays off, and nobody starts it.",
        # Whoever takes it up again sees first that nobody started it.
        "Whoever begins it asks the machine first what 5 asks of one that went: it says `TERMINATED`, by the "
        "`describe` of 3.2, `fastpathctl closed ADDRESS` exits 0 for it, and `fastpathctl node ADDRESS` says the "
        "epoch that 3.3 wrote down.",
        "A machine that never joined has no row to ask so: of it 3.3 wrote down that its address has none, "
        "and in the place of those two the command of 1 still gives that address for it, and `fastpathctl node "
        "ADDRESS` still says of that address what 3.3 says of one with no row.",
        "One that does not was started since, and goes through 3 and this read again.",
        "It is not removed, and the pin, the script and its entry stay as they are: no change of Terraform is "
        "made in a hurry, and this text deletes no machine but 17 and 18, in 5.",
        "While a new node is off so, no other is made, and the hand-over below does not begin.",
        "What follows is a change of its own, reviewed as one: a release pinned that mends the fault, which a "
        "node made anew takes (\"For each node replaced\"), or the removal of the node that is off.",
        "A machine whose making ended in an error goes back the same way, and it holds up more: Terraform would "
        "make it again in its place, so every apply's plan deletes it and is refused "
        "(`scripts/deploy/check_terraform_plan.py`) until that change of its own has removed it.",
        # The hand-over itself, and when it begins.
        "**The hand-over is forward: 17 and 18 go, and 19 and 20 stay.**",
        "It begins once each of 19 and 20 has passed the checks of \"For each node replaced\", step 1, and both "
        "have served for as long as the change is watched.",
        "One person makes it, on a fleet that nobody else touches: from 3 until 6 has ended nobody else starts, "
        "stops, resets or changes a machine of the four, and no other change under `infra/` is merged.",
        # What is written down is what a node says when the hand-over begins, and nothing from before.
        "1. Write down for each node of the four its address and what `fastpathctl node ADDRESS` says of it now: "
        "`\"Found\"`, `\"State\"` and `\"Epoch\"`.",
        "That epoch is the one that the gate of 2 holds the node to.",
        "Nothing that was written down earlier is asked for: what a node runs is read from the node, by the gate.",
        # Step 3 says who else it is for.
        "3. Each of the pair that goes, one at a time, once 2 holds, or once 2 says that the machine is a forced "
        "exit (and a new node that goes back, alone and with no gate, as said above):",
        "The replacement is complete only then.",
    ):
        assert flat.count(sentence) == 1, sentence
    # The order of the opening: what the way back is, then how a new node goes back, then the hand-over.
    order = [flat.index(text) for text in (
        "**Going back is 17 and 18 as they run now, and only until one of them is touched.**",
        "A new node goes back by being taken out of service",
        "**The hand-over is forward: 17 and 18 go, and 19 and 20 stay.**",
        "1. Write down for each node of the four",
        "2. The gate: the pair that stays serves",
        "3. Each of the pair that goes, one at a time",
        "4. Ten minutes after the last of the pair said `TERMINATED`",
        "5. Remove the pair that went:",
        "6. Once an instance is gone nothing of it can start again")]
    assert order == sorted(order)
    # Nothing of the text removes a new node, puts a machine into Terraform's state by hand, or keeps the
    # backend's groups as they are by a block: each was a branch of going back by removal, which is no
    # longer this text's.
    lowered = flat.lower()
    for gone in ("going back,", "going forward", "terraform import", "ignore_changes", "half made", "taken out whole",
                 "taking out whole", "mending forward", "the rule above", "is taken into the state", "taken in first",
                 "nothing is listed", "a machine is listed", "before the change that pins the release is applied",
                 "as soon as the machine exists", "the pair that goes back", "19 and 20 going back"):
        assert gone not in lowered, gone
    assert flat.count("Going back") == 1 and flat.count("goes back") == 6
    # And the one step that deletes is of the pair that went, which the hand-over names as 17 and 18.
    assert flat.count("5. Remove the pair that went: first its groups from the backend, in one change") == 1
    assert "terraform -chdir=infra state list" in flat and "terraform -chdir=infra apply" not in flat
    assert "terraform -chdir=infra destroy" not in flat and "terraform -chdir=infra state rm" not in flat
    # What "17 and 18 write no row of the table" stands on: a node keeps the script that it was made with,
    # and the flag is in the script that the repository has now.
    tf = (ROOT / "infra" / "fastpath.tf").read_text(encoding="utf-8")
    nodes = tf[tf.index('resource "google_compute_instance" "fastpath_node"'):]
    nodes = nodes[: nodes.index("\n}\n")]
    # As a line of its own that Terraform reads, and no comment.
    assert len(re.findall(r"^\s*ignore_changes\s*=\s*\[metadata_startup_script\]$", nodes, re.MULTILINE)) == 1
    script = (ROOT / "infra" / "fastpath_node_startup.sh.tftpl").read_text(encoding="utf-8")
    assert script.count("  -write-settles \\\n") == 1
    assert "Nothing writes the table before the first node with the flag" in flat
    # A plan that deletes or replaces is refused by the workflow, whatever it is of.
    guard = (ROOT / "scripts" / "deploy" / "check_terraform_plan.py").read_text(encoding="utf-8")
    assert '            if "delete" in actions:\n                deletions.append(resource["address"])\n' in guard
    assert "        if deletions:\n" in guard and guard.count("            return 1\n") == 1


def test_the_pairs_groups_leave_the_backend_by_the_retiring_list() -> None:
    """5's first change takes the groups of the pair that went out of the
    backend by naming its machines in `local.fastpath_edge_retiring`: the
    backend has the group of every node of the map but of those. No machine
    is named there before that change. A node named there would serve its
    members and never the edge, with every check of its row passing, so the
    list is held here, and the change that names machines changes this line
    with it."""
    flat = " ".join(_section().split())
    backend = (ROOT / "infra" / "fastpath_edge_backend.tf").read_text(encoding="utf-8")
    # Every node of the map has a group, whose name is the machine's with `-edge`.
    group = backend[backend.index('resource "google_compute_instance_group" "fastpath_edge" {\n'):]
    group = group[: group.index("\n}\n")]
    assert re.findall(r"^  (for_each|name|zone|instances)\s*=\s*(.+)$", group, re.MULTILINE) == [
        ("for_each", "google_compute_instance.fastpath_node"), ("name", '"${each.key}-edge"'),
        ("zone", "each.value.zone"), ("instances", "[each.value.self_link]")]
    # The backend has each group but those of the machines that the list names.
    service = backend[backend.index('resource "google_compute_backend_service" "fastpath_edge" {\n'):]
    service = service[: service.index("\n}\n")]
    assert re.findall(r"^  name\s*=\s*(.+)$", service, re.MULTILINE) == ['"tr-fastpath-edge-backend"']
    assert re.findall(r"^\s*for_each = \{\n((?:.*\n)*?)\s*\}$", service, re.MULTILINE) == [
        "      for name, group in google_compute_instance_group.fastpath_edge : name => group\n"
        "      if !contains(local.fastpath_edge_retiring, name)\n"]
    assert re.findall(r"^\s*group\s*=\s*(.+)$", service, re.MULTILINE) == ["backend.value.self_link"]
    # The port that the backend asks a group for by name is the edge's, which the balancer's
    # check asks as well: a group that named the members' port would be healthy and serve nothing.
    assert re.findall(r"^  named_port \{\n    name = (.+)\n    port = (.+)\n  \}$", group, re.MULTILINE) == [
        ('"edge"', "local.fastpath_edge_port")]
    assert re.findall(r"^  port_name\s*=\s*(.+)$", service, re.MULTILINE) == ['"edge"']
    # And Terraform is not told to leave the backend's groups as they are: the change that names
    # machines as retiring is what takes their groups out.
    assert "lifecycle" not in service and "ignore_changes" not in service
    # And none retires now. The change that names machines as retiring changes this line with it,
    # and each removal's change takes its machine's name out again: the runbook says so.
    assert re.findall(r"^\s*fastpath_edge_retiring\s*=\s*(.+)$", backend, re.MULTILINE) == ["[]"]
    for sentence in (
        "5. Remove the pair that went: first its groups from the backend, in one change "
        "(`local.fastpath_edge_retiring`), then its instances, one at a time, each by a change of its own and by "
        "hand, as \"For each node replaced\" does.",
        "The change that names machines as retiring changes with it the one line of "
        "`tests/test_fastpath_hand_over.py` that holds that list, which is `[]` while no machine retires, and each "
        "removal's change takes its machine's name out of both again.",
        "After the first change's apply the backend's own list, by the `describe` of 3.1, has no group of the "
        "pair (a group's name is its machine's with `-edge`), before any instance is removed.",
    ):
        assert flat.count(sentence) == 1, sentence
    # The list that 3.1 reads is of that backend, by its name.
    assert _fenced(_section(), "backend-services describe") == [[
        "gcloud compute backend-services describe tr-fastpath-edge-backend --global \\",
        "--project=quill-cloud-proxy --format='value(backends[].group)'"]]
