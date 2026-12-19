package auditor

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"slices"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// repairBench is a packBench whose pack the sweep finds, at a time the test sets.
type repairBench struct {
	*packBench
	now   time.Time
	lines []string
}

func newRepairBench(t *testing.T, n int) *repairBench {
	t.Helper()
	b := &repairBench{packBench: newPackBench(t, n), now: start}
	b.pending.events = new([]string)
	b.found()
	clock := func() time.Time { return b.now }
	b.p.cfg.Clock, b.p.settles.clock = clock, clock
	b.p.logf = func(format string, args ...any) { b.lines = append(b.lines, fmt.Sprintf(format, args...)) }
	return b
}

// found has the sweep find the bench's pack, with its work not done.
func (b *repairBench) found() {
	b.pending.packs = []store.Pack{b.pack}
	b.pending.fakePending.found = []store.PendingPack{{Ref: b.ref, CommitVersion: b.pack.CommitVersion}}
}

// late takes a winner's staged record away, and returns what stages it.
func (b *repairBench) late(id string) (stage func()) {
	record := b.pending.staged[id]
	delete(b.pending.staged, id)
	return func() { b.pending.staged[id] = record }
}

// lateToo adds winners to the pack whose record is not staged.
func (b *repairBench) lateToo(n int) {
	for i := range n {
		b.pack.Winners = append(b.pack.Winners, store.Winner{AuthorizationID: fmt.Sprintf("late-%04d", i), Kind: "settle",
			Work: encoded(Work{V: 1, Digest: []byte("d")})})
	}
	b.found()
}

// sweep sweeps once after a while, and returns what was told and said.
func (b *repairBench) sweep(after time.Duration) (alerts, lines []string) {
	b.now = b.now.Add(after)
	b.alerts, b.lines = nil, nil
	b.p.sweep(context.Background())
	return b.alerts, b.lines
}

// waits puts winners in the table with no record staged, their pack's work done.
func (b *repairBench) waits(ids ...string) {
	b.pending.fakePending.found = nil
	for _, w := range b.pack.Winners {
		if slices.Contains(ids, w.AuthorizationID) {
			b.pending.quarantine(b.ref, w)
		}
	}
}

// reap puts a reap in the table, with its record staged.
func (b *repairBench) reap(ref store.LeaseRef, id string, boot []byte) {
	b.pending.quarantine(ref, store.Winner{AuthorizationID: id, Kind: "reap", Charge: 4, Work: encoded(Work{V: 1, Digest: []byte("r"), Boot: boot})})
	b.pending.staged[id] = store.StagedRecord{AuthorizationID: id, Digest: []byte("r"), Body: []byte(`{}`)}
}

const missing001 = AlertSettleQuarantined + ": lease-001 reason=record_missing"

// A pack waits RecordWait, from when the sweep first saw it, for its last record.
// Then it goes on without that winner, which is told of each time the table is read
// until its record comes, and then has all its work done, its rows before it is out of
// the table; nothing is done twice, and no staged record goes before its lease does.
func TestAPackGoesOnWithoutALateRecordWhichIsRepaired(t *testing.T) {
	b := newRepairBench(t, 3)
	stage := b.late("lease-001")
	for _, after := range []time.Duration{0, RecordWait - time.Nanosecond} {
		if alerts, _ := b.sweep(after); len(b.pending.marked) != 0 || len(b.store.kept) != 0 || len(alerts) != 0 {
			t.Fatalf("marked %v, kept %v, told %v after %v", b.pending.marked, b.store.kept, alerts, after)
		}
	}
	alerts, lines := b.sweep(time.Nanosecond)
	if !slices.Equal(b.pending.marked, []int64{9}) || !maps.Equal(b.store.kept, map[string]string{"lease-001": store.QuarantineMissing}) {
		t.Fatalf("marked %v, kept %v once it had waited", b.pending.marked, b.store.kept)
	}
	if want := (settleTally{missing: 1}).line(); !slices.Equal(lines, []string{want}) || len(alerts) != 0 {
		t.Fatalf("said %q, told %v, want %q", lines, alerts, want)
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-002": 2}) || len(b.store.sent) != 1 || len(b.topic.sent) != 2 {
		t.Fatalf("wrote %v, sent %v, published %v", got, b.sizes(), b.topic.sent)
	}
	for range 2 {
		alerts, lines = b.sweep(DefaultDropEvery)
		if want := (settleTally{waiting: 1}).line(); !slices.Equal(lines, []string{want}) || !slices.Equal(alerts, []string{missing001}) {
			t.Fatalf("said %q, told %v, want %q", lines, alerts, want)
		}
	}
	// Between two reads of the table nothing is told again.
	if alerts, lines = b.sweep(DefaultDropEvery - time.Nanosecond); len(alerts)+len(lines) != 0 {
		t.Fatalf("said %q, told %v", lines, alerts)
	}
	stage()
	b.p.repairs.refused["lease-001"] = 0 // Its rows were refused once, say.
	alerts, lines = b.sweep(time.Nanosecond)
	if want := (settleTally{written: 1, repaired: 1}).line(); !slices.Equal(lines, []string{want}) || len(alerts) != 0 {
		t.Fatalf("said %q, told %v, want %q", lines, alerts, want)
	}
	if got := b.pending.wroteOf(); !maps.Equal(got, map[string]int{"lease-000": 2, "lease-001": 2, "lease-002": 2}) ||
		len(b.store.kept) != 0 || !slices.Equal(leaseIDs(b.store.sent[len(b.store.sent)-1]), []string{"lease-001"}) ||
		!slices.Equal(b.topic.sent, []string{"lease-000/outcome", "lease-002/outcome", "lease-001/outcome"}) {
		t.Fatalf("wrote %v, kept %v, published %v", got, b.store.kept, b.topic.sent)
	}
	if alerts, lines = b.sweep(DefaultDropEvery); len(alerts)+len(lines) != 0 || len(b.store.sent) != 2 || len(b.pending.dropped) != 0 {
		t.Fatalf("said %q, told %v, sent %v, dropped %v after", lines, alerts, b.sizes(), b.pending.dropped)
	}
	if n := len(b.p.repairs.rows) + len(b.p.repairs.done) + len(b.p.repairs.refused); n != 0 {
		t.Errorf("%d marks are kept of one that is finished", n)
	}
}

// A record that is staged as its pack gives up on it is the pack's still, and one
// whose pack is done by another node is in no table.
func TestAPackTakesARecordStagedAsItGivesUp(t *testing.T) {
	b := newRepairBench(t, 2)
	b.pending.staging = b.late("lease-001")
	b.sweep(0)
	if b.sweep(RecordWait); len(b.pending.marked) != 0 || len(b.store.kept) != 0 {
		t.Fatalf("marked %v, kept %v", b.pending.marked, b.store.kept)
	}
	if b.sweep(time.Second); !slices.Equal(b.pending.marked, []int64{9}) || b.pending.wroteOf()["lease-001"] != 2 || len(b.store.kept) != 0 {
		t.Fatalf("marked %v, wrote %v, kept %v", b.pending.marked, b.pending.wroteOf(), b.store.kept)
	}
}

// One of the first part that is staged after all leaves the pack to do, whatever the
// last part says, and then only that one is left of it.
func TestAPackInPartsWaitsForTheOneStagedAsItGivesUp(t *testing.T) {
	b := newRepairBench(t, 1)
	b.lateToo(store.MaxRepair)
	b.pending.staging = b.late("lease-000")
	b.sweep(0)
	if b.sweep(RecordWait); len(b.store.kept) != store.MaxRepair || len(b.pending.marked) != 0 {
		t.Fatalf("%d kept, marked %v", len(b.store.kept), b.pending.marked)
	}
	b.pending.calls = nil
	if b.sweep(time.Second); slices.Contains(b.pending.calls, "QuarantineUnstaged") || !slices.Equal(b.pending.marked, []int64{9}) {
		t.Fatalf("called %v, marked %v", b.pending.calls, b.pending.marked)
	}
}

// Whatever fails as a pack gives up on a record leaves it as it was, and the next
// sweep does what is left.
func TestAPackGivesUpAgainAfterAFailure(t *testing.T) {
	b := newRepairBench(t, 2)
	b.late("lease-001")
	b.sweep(0)
	b.pending.failing = map[string]bool{"QuarantineUnstaged": true}
	if b.sweep(RecordWait); len(b.pending.marked) != 0 || len(b.store.kept) != 0 {
		t.Fatalf("marked %v, kept %v with the table not written", b.pending.marked, b.store.kept)
	}
	b.pending.failing = nil
	if b.sweep(time.Second); !slices.Equal(b.pending.marked, []int64{9}) || len(b.store.kept) != 1 || len(b.store.sent) != 1 {
		t.Fatalf("marked %v, kept %v, sent %v", b.pending.marked, b.store.kept, b.sizes())
	}
}

// A pack that gave up on more winners than one transaction takes does so in parts, and
// the table is read in pages.
func TestManyLateRecordsGoInParts(t *testing.T) {
	b := newRepairBench(t, 1)
	b.lateToo(store.MaxRepair)
	b.late("lease-000")
	b.sweep(0)
	b.pending.calls = nil
	if b.sweep(RecordWait); len(b.store.kept) != store.MaxRepair+1 || !slices.Equal(b.pending.marked, []int64{9}) {
		t.Fatalf("%d kept, marked %v", len(b.store.kept), b.pending.marked)
	}
	alerts, _ := b.sweep(DefaultDropEvery)
	pass := []string{"ReadQuarantine", "Retired", "ReadQuarantine", "Retired"}
	if want := slices.Concat([]string{"QuarantineUnstaged", "QuarantineUnstaged"}, pass, pass); !slices.Equal(b.pending.calls, want) {
		t.Fatalf("called %v, want %v", b.pending.calls, want)
	}
	// All are told of but the one past maxAlerts, which is counted.
	if want := (settleTally{waiting: maxAlerts + 1, untold: 1}).line(); len(alerts) != maxAlerts || !slices.Equal(b.lines, []string{want}) {
		t.Fatalf("told of %d, said %q, want %q", len(alerts), b.lines, want)
	}
}

// Whatever else the late winner is, its way out of the table is its own.
func TestRepairFinishesEachWinnerItsOwnWay(t *testing.T) {
	const load = `{"boot":"Ym9vdA==","charge":5,"request":"r-1"}`
	for name, c := range map[string]struct {
		change         func(t *testing.T, b *repairBench)
		kept           string
		sent, recorded int
		said           settleTally
		alerts         []string
	}{
		"a settle that Python has written": {func(_ *testing.T, b *repairBench) {
			b.row("gwa-001", func(r *store.CompareAuthRow) {
				r.Settled, r.FinalizationOutcome = true, text("settled")
				r.FinalizedCostMicrodollars.Int64, r.FinalizedCostMicrodollars.Valid = b.pack.Winners[1].Charge, true
			})
			b.store.answer = func(store.WonSettle) store.SettleResult { return store.SettleResult{Done: store.SettleAlready} }
		}, "", 1, 2, settleTally{already: 1, repaired: 1}, nil},
		"one that is Python's to write": {func(_ *testing.T, b *repairBench) {
			b.row("gwa-001", func(r *store.CompareAuthRow) { r.Marked = false })
			b.store.answer = func(store.WonSettle) store.SettleResult { return store.SettleResult{Done: store.SettleUnmarked} }
		}, "", 1, 2, settleTally{unmarked: 1, repaired: 1}, nil},
		"a record that is not its row's": {func(t *testing.T, b *repairBench) {
			delete(b.store.res, *parseVector(t, string(b.pending.staged["lease-001"].Body)).ReservationID)
		},
			store.QuarantineReservation, 1, 2, settleTally{quarantined: 1, repaired: 1},
			[]string{AlertSettleQuarantined + ": gwa-001 lease_auth=lease-001 reason=reservation_not_open"}},
		"a reap": {func(_ *testing.T, b *repairBench) {
			b.reap(b.ref, "lease-001", nil)
		}, "", 0, 2, settleTally{repaired: 1}, []string{AlertNoBootBinding + ": lease-001"}},
		"the load generator's": {func(_ *testing.T, b *repairBench) {
			b.pending.quarantine(b.ref, store.Winner{AuthorizationID: "lease-001", Kind: "settle", Charge: 5,
				Work: encoded(Work{V: 1, Digest: sum(load)})})
			b.pending.staged["lease-001"] = store.StagedRecord{AuthorizationID: "lease-001", Digest: sum(load), Body: []byte(load)}
		}, "", 0, 2, settleTally{repaired: 1}, nil},
	} {
		t.Run(name, func(t *testing.T) {
			b := newRepairBench(t, 2)
			b.waits("lease-001")
			c.change(t, b)
			alerts, lines := b.sweep(0)
			if b.store.kept["lease-001"] != c.kept || len(b.store.sent) != c.sent || b.pending.wroteOf()["lease-001"] != c.recorded {
				t.Fatalf("kept %v, sent %v, recorded %v", b.store.kept, b.sizes(), b.pending.wroteOf())
			}
			if !slices.Equal(lines, []string{c.said.line()}) || !slices.Equal(alerts, c.alerts) {
				t.Fatalf("said %q, told %q, want %q and %q", lines, alerts, c.said.line(), c.alerts)
			}
			// It is done, and told of, once: whatever is still there is a person's.
			if alerts, lines = b.sweep(DefaultDropEvery); len(alerts)+len(lines) != 0 || len(b.store.sent) != c.sent {
				t.Fatalf("said %q, told %q, sent %v after", lines, alerts, b.sizes())
			}
		})
	}
}

// A settle whose rows Spanner does not take stays in the table, whatever else of it
// was recorded, and then a person has it.
func TestRepairKeepsASettleWhoseRowsAreRefused(t *testing.T) {
	b := newRepairBench(t, 2)
	b.waits("lease-000", "lease-001")
	bad := status.Error(codes.OutOfRange, "")
	b.refuse(bad, "lease-001")
	alerts, lines := b.sweep(0)
	if !maps.Equal(b.store.kept, map[string]string{"lease-001": store.QuarantineMissing}) || !slices.Equal(alerts, []string{missing001}) ||
		!slices.Equal(lines, []string{(settleTally{written: 1, refused: 1, repaired: 1, waiting: 1}).line()}) {
		t.Fatalf("kept %v, told %v, said %q", b.store.kept, alerts, lines)
	}
	// Refused again, it waits on, till others' rows were written since: then it is a
	// person's, for that.
	if b.sweep(DefaultDropEvery); b.store.kept["lease-001"] != store.QuarantineMissing {
		t.Fatalf("kept %v", b.store.kept)
	}
	b.p.settles.batches++
	alerts, lines = b.sweep(DefaultDropEvery)
	if want := AlertSettleQuarantined + ": gwa-001 lease_auth=lease-001 reason=rows_refused diff=" + errorClass(bad); !maps.Equal(
		b.store.kept, map[string]string{"lease-001": store.QuarantineRefused}) || !slices.Equal(alerts, []string{want}) ||
		!slices.Equal(lines, []string{(settleTally{quarantined: 1, repaired: 1}).line()}) {
		t.Fatalf("kept %v, told %v, said %q", b.store.kept, alerts, lines)
	}
}

// A pack whose last record does not come is still not done while the rows of any
// of its settles are refused, wherever in it that one is: nothing would come back
// to write them.
func TestAPackIsNotDoneWhileAnyOfItsSettlesIsRefused(t *testing.T) {
	for _, refused := range []string{"lease-000", "lease-001", "lease-002"} {
		for _, late := range []string{"", "lease-003"} {
			b := newRepairBench(t, 4)
			// None is staged till then, so that one sweep does the work of all.
			var stage []func()
			for _, w := range b.pack.Winners {
				if come := b.late(w.AuthorizationID); w.AuthorizationID != late {
					stage = append(stage, come)
				}
			}
			b.sweep(0)
			for _, come := range stage {
				come()
			}
			b.refuse(status.Error(codes.OutOfRange, ""), refused)
			b.sweep(RecordWait)
			want := map[string]string{}
			if late != "" {
				want[late] = store.QuarantineMissing
			}
			if len(b.pending.marked) != 0 || !maps.Equal(b.store.kept, want) {
				t.Fatalf("%s refused, %q late: marked %v, kept %v", refused, late, b.pending.marked, b.store.kept)
			}
			b.refuse(nil)
			if b.sweep(time.Nanosecond); !slices.Equal(b.pending.marked, []int64{9}) || b.pending.wroteOf()[refused] != 2 {
				t.Fatalf("%s refused, %q late: marked %v, wrote %v", refused, late, b.pending.marked, b.pending.wroteOf())
			}
		}
	}
}

// One whose lease has retired was Python's to write, and leaves the table with
// nothing written; one whose lease has not waits. One with its record is finished,
// whatever its lease, and is not counted twice.
func TestRepairClearsWhatARetiredLeaseLeft(t *testing.T) {
	b := newRepairBench(t, 3)
	b.waits("lease-000", "lease-001")
	b.late("lease-000")
	b.late("lease-001")
	other := store.LeaseRef{Workspace: "ws-1", LeaseID: "another"}
	e := b.pending.entries["lease-000"]
	e.Ref = other
	b.pending.entries["lease-000"] = e
	b.reap(other, "lease-reap", boot)
	b.pending.gone = map[store.LeaseRef]bool{other: true}
	alerts, lines := b.sweep(0)
	if !maps.Equal(b.store.kept, map[string]string{"lease-001": store.QuarantineMissing}) || !slices.Equal(alerts, []string{missing001}) ||
		!slices.Equal(lines, []string{(settleTally{repaired: 1, retired: 1, waiting: 1}).line()}) {
		t.Fatalf("kept %v, told %v, said %q", b.store.kept, alerts, lines)
	}
	if len(b.store.sent) != 0 || !maps.Equal(b.pending.wroteOf(), map[string]int{"lease-reap": 2}) ||
		!slices.Equal(b.topic.sent, []string{"lease-reap/outcome"}) {
		t.Fatalf("sent %v, wrote %v, published %v", b.sizes(), b.pending.wroteOf(), b.topic.sent)
	}
}

// A record with no boot binding is told of as it is written, and not again with
// another's.
func TestRepairTellsOnceOfARecordWithNoBoot(t *testing.T) {
	b := newRepairBench(t, 1)
	b.waits()
	for _, c := range []struct {
		id   string
		boot []byte
		want string
	}{{"lease-a", nil, AlertNoBootBinding + ": lease-a"}, {"lease-b", boot, ""}} {
		b.reap(b.ref, c.id, c.boot)
		if alerts, _ := b.sweep(DefaultDropEvery); strings.Join(alerts, " ") != c.want || len(b.store.kept) != 0 {
			t.Fatalf("%s: told %v, want %q, kept %v", c.id, alerts, c.want, b.store.kept)
		}
	}
}

// An entry that cannot be worked, and what is a person's already, hold up no other.
func TestRepairPassesOverWhatItCannotWork(t *testing.T) {
	b := newRepairBench(t, 4)
	b.waits("lease-000", "lease-001", "lease-002", "lease-003")
	b.pending.entries["lease-000"] = store.QuarantineEntry{Ref: b.ref}
	b.store.kept["lease-001"] = store.QuarantineReservation
	for id, work := range map[string]string{"lease-002": `{"v":1}`} {
		e := b.pending.entries[id]
		e.Winner.Work = json.RawMessage(work)
		b.pending.entries[id] = e
	}
	refund := store.Winner{AuthorizationID: "lease-refund", Kind: "refund", Work: encoded(Work{V: 1, Boot: boot})}
	b.pending.quarantine(b.ref, refund)
	alerts, _ := b.sweep(0)
	var want []string
	for _, id := range []string{"lease-000", "lease-002", "lease-refund"} {
		want = append(want, AlertUnreadableWork+": "+id)
	}
	for _, id := range []string{"lease-000", "lease-002", "lease-refund"} {
		want = append(want, AlertSettleQuarantined+": "+id+" reason=record_missing")
	}
	if !slices.Equal(alerts, want) || len(b.store.sent) != 1 || !slices.Equal(leaseIDs(b.store.sent[0]), []string{"lease-003"}) {
		t.Fatalf("told %v, sent %v, want %v", alerts, b.sizes(), want)
	}
}

// A call that fails is said by its class and the entry waits for the next pass,
// which does what was not done and nothing twice.
func TestRepairGoesOnAfterAFailure(t *testing.T) {
	const passes = 2
	for name, c := range map[string]struct {
		fail func(b *repairBench, on bool)
		// published and sent are by how many passes, and said is in the first's line.
		published, sent int
		said            string
	}{
		"the read of the table": {func(b *repairBench, on bool) { b.pending.failing = map[string]bool{"ReadQuarantine": on} },
			1, 1, "auditor: the quarantined settles cannot be read: "},
		"the publish": {func(b *repairBench, on bool) { b.topic.failAuth = map[string]bool{"lease-001": on} },
			1, 1, "cannot be finished: "},
		"the records": {func(b *repairBench, on bool) {
			if b.pending.failWrite = nil; on {
				b.pending.failWrite = fmt.Errorf("not now")
			}
		}, passes, 1, "cannot be finished: "},
		"the rows": {func(b *repairBench, on bool) {
			if b.store.fail = nil; on {
				b.store.fail = func([]store.WonSettle) error { return fmt.Errorf("not now") }
			}
		}, 1, passes, "cannot be finished: "},
	} {
		t.Run(name, func(t *testing.T) {
			b := newRepairBench(t, 2)
			b.waits("lease-001")
			c.fail(b, true)
			_, lines := b.sweep(0)
			if len(lines) == 0 || !strings.Contains(lines[0], c.said) || b.store.kept["lease-001"] != store.QuarantineMissing {
				t.Fatalf("said %q, kept %v", lines, b.store.kept)
			}
			c.fail(b, false)
			if alerts, _ := b.sweep(DefaultDropEvery); len(alerts) != 0 || len(b.store.kept) != 0 {
				t.Fatalf("told %v, kept %v after", alerts, b.store.kept)
			}
			if len(b.topic.sent) != c.published || len(b.store.sent) != c.sent || b.pending.wroteOf()["lease-001"] != 2 {
				t.Fatalf("published %v, sent %v, wrote %v", b.topic.sent, b.sizes(), b.pending.wroteOf())
			}
		})
	}
	// What the commit of its rows does not take out, the next pass does; and what the
	// leases say is asked again.
	b := newRepairBench(t, 2)
	b.waits("lease-000")
	b.reap(b.ref, "lease-reap", boot)
	b.late("lease-000")
	b.pending.gone = map[store.LeaseRef]bool{b.ref: true}
	b.pending.failing = map[string]bool{"ClearMissing": true, "Retired": true}
	if _, lines := b.sweep(0); len(lines) != 3 || len(b.store.kept) != 2 {
		t.Fatalf("said %q, kept %v", lines, b.store.kept)
	}
	b.pending.failing = nil
	if b.sweep(DefaultDropEvery); len(b.store.kept) != 0 || b.pending.wroteOf()["lease-reap"] != 2 || len(b.topic.sent) != 1 {
		t.Fatalf("kept %v, wrote %v, published %v", b.store.kept, b.pending.wroteOf(), b.topic.sent)
	}
}

// Nothing gives up on a record, and no table is read, while Python writes every
// settle's rows.
func TestNothingIsRepairedWithoutASettleWriter(t *testing.T) {
	b := newRepairBench(t, 1)
	var events []string
	s := &fakePending{events: &events, found: []store.PendingPack{{Ref: b.ref, CommitVersion: 9}}}
	p, err := NewPending(PendingConfig{Store: s, Records: b.topic, Every: time.Hour, Limit: 10, Wait: time.Second,
		Alert: func(string, string) {}, Clock: func() time.Time { return b.now }})
	if err != nil {
		t.Fatal(err)
	}
	p.sweep(context.Background())
	b.now = b.now.Add(2 * RecordWait)
	p.sweep(context.Background())
	if done, err := p.do(context.Background(), b.ref, b.pack, true); done || err != nil {
		t.Fatalf("done %v, %v", done, err)
	}
	s.staged = true
	if done, err := p.do(context.Background(), b.ref, b.pack, true); !done || err != nil || events[len(events)-1] != "drop lease-000" {
		t.Fatalf("done %v, %v, %v", done, err, events)
	}
}
