package owner

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"reflect"
	"slices"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakeRecords is the record topic: it keeps what is published to it, and
// fails that many publishes.
type fakeRecords struct {
	mu      sync.Mutex
	failing int
	auths   []string
	data    [][]byte
	// hold, when set, holds each acknowledgement until it closes; afterHold,
	// when set, holds a cancelled wait until it closes; cancelled, when set,
	// hears of each such wait, waited of each held wait's end, and begun of
	// each publish.
	hold, afterHold, cancelled, waited, begun chan struct{}
}

type recordAnswer struct {
	id                                 string
	err                                error
	hold, afterHold, cancelled, waited chan struct{}
}

func (a recordAnswer) Wait(ctx context.Context) (string, error) {
	if a.hold != nil {
		if a.waited != nil {
			defer func() { a.waited <- struct{}{} }()
		}
		select {
		case <-a.hold:
		case <-ctx.Done():
			if a.cancelled != nil {
				a.cancelled <- struct{}{}
			}
			if a.afterHold != nil {
				<-a.afterHold
			}
			return "", ctx.Err()
		}
	}
	return a.id, a.err
}

func (r *fakeRecords) Publish(authorization, kind string, data []byte) Waiter {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.failing > 0 {
		r.failing--
		return recordAnswer{err: fmt.Errorf("the record topic failed")}
	}
	r.auths = append(r.auths, authorization+"/"+kind)
	r.data = append(r.data, slices.Clone(data))
	if r.begun != nil {
		select {
		case r.begun <- struct{}{}:
		default:
		}
	}
	return recordAnswer{id: fmt.Sprintf("m%d", len(r.auths)), hold: r.hold, afterHold: r.afterHold,
		cancelled: r.cancelled, waited: r.waited}
}

func (r *fakeRecords) published() ([]string, [][]byte) {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.auths), slices.Clone(r.data)
}

// adoptFixture is an owner with a store and the record topic, and a grace
// of a minute, with the changes given.
func adoptFixture(t *testing.T, changes ...func(*Config)) (*fixture, *fakeSpanner, *fakeRecords) {
	t.Helper()
	sp := newFakeSpanner()
	sp.expiry = start.Add(10 * time.Minute)
	rec := &fakeRecords{}
	f := newFixture(t, 1000, nil, func(c *Config) {
		c.Spanner, c.Node, c.RenewEvery, c.Window, c.KeyStatus = sp, "owner-1", time.Hour, 30*time.Second, 7
		c.Grace, c.Records = time.Minute, rec
		for _, change := range changes {
			change(c)
		}
	})
	return f, sp, rec
}

// terminals are the lease's terminal records, in order: a renewal round's
// checkpoints aside.
func terminals(t *testing.T, f *fixture) []record.Record {
	t.Helper()
	var out []record.Record
	for _, r := range f.log.records(t, "lease-1") {
		if r.Kind.Terminal() {
			out = append(out, r)
		}
	}
	return out
}

func lastTerminal(t *testing.T, f *fixture) record.Record {
	t.Helper()
	ts := terminals(t, f)
	if len(ts) == 0 {
		return record.Record{}
	}
	return ts[len(ts)-1]
}

func renew(t *testing.T, f *fixture) {
	t.Helper()
	if err := f.owner.Renew(context.Background()); err != nil {
		t.Fatal(err)
	}
}

// renewAndReap is a renewal round, then a pass of the reaper.
func renewAndReap(t *testing.T, f *fixture) {
	t.Helper()
	renew(t, f)
	if err := f.owner.Reap(context.Background()); err != nil {
		t.Fatal(err)
	}
}

// TestARenewalAdoptsTheFirstRow: a front door's terminal for an undecided
// hold is published as the owner's own record, carrying the row's record ID,
// its raise counted as allocation, so the overrun it covered needs no
// shortfall; a later row of the hold, a later read, and a later settle
// change nothing.
func TestARenewalAdoptsTheFirstRow(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 10, false)
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 15, Estimate: 10,
		DoorRaise: 5, Digest: sum("d1")}, start.Add(time.Second))
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d2", Kind: "refund", Estimate: 10,
		Digest: sum("d2")}, start.Add(2*time.Second))
	before := f.lease.Books()
	renew(t, f)
	r := lastTerminal(t, f)
	if r.Kind != record.Settle || r.Auth != a || r.Drain != "d1" || r.Charge != 15 || string(r.Digest) != string(sum("d1")) ||
		r.Shortfall != 0 {
		t.Fatalf("the adopted record: %+v", r)
	}
	if b := f.lease.Books(); b.Allocation != before.Allocation+5 || b.Consumed != 15 || b.Held != before.Held-10 ||
		b.Shortfall != 0 {
		t.Fatalf("the books after the adoption: %+v, before %+v", b, before)
	}
	n := len(terminals(t, f))
	renew(t, f)
	if got := len(terminals(t, f)); got != n {
		t.Fatalf("%d records after another renewal, %d before", got, n)
	}
	sp.mu.Lock()
	cursors := slices.Clone(sp.cursors)
	sp.mu.Unlock()
	if len(cursors) != 2 || !cursors[0].IsZero() || !cursors[1].Equal(start.Add(2*time.Second)) {
		t.Fatalf("the drain log's reads were from %v; the second from the first's read", cursors)
	}
	if out, err := f.lease.Settle(ctx, a, 12, sum("late")); err != nil || out.Kind != record.Settle || out.Charge != 15 {
		t.Fatalf("a settle after the adoption: %+v %v", out, err)
	}
}

// TestARowOfADecidedHoldIsNotAdopted: the owner's terminal came first in
// the lease's order; the row changes nothing, its raise included.
func TestARowOfADecidedHoldIsNotAdopted(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 10, false)
	if _, err := f.lease.Settle(ctx, a, 4, sum("a")); err != nil {
		t.Fatal(err)
	}
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 15, Estimate: 10,
		DoorRaise: 5, Digest: sum("d1")}, start.Add(time.Second))
	n, before := len(terminals(t, f)), f.lease.Books()
	renew(t, f)
	if got, b := len(terminals(t, f)), f.lease.Books(); got != n || b.Allocation != before.Allocation {
		t.Fatalf("a row of a decided hold: %d records, %d before; books %+v, before %+v", got, n, b, before)
	}

	// Keep another hold open so held room stays positive if decide were called again.
	f2, sp2, _ := adoptFixture(t)
	a2 := f2.admit(t, 10, false)
	_ = f2.admit(t, 10, false)
	if _, err := f2.lease.Settle(ctx, a2, 4, sum("a2")); err != nil {
		t.Fatal(err)
	}
	sp2.appendRow("lease-1", store.DrainRow{AuthorizationID: a2, RecordID: "d2", Kind: "settle", Charge: 15, Estimate: 10,
		DoorRaise: 5, Digest: sum("d2")}, start.Add(time.Second))
	n2, before2 := len(terminals(t, f2)), f2.lease.Books()
	renew(t, f2)
	if got, b := len(terminals(t, f2)), f2.lease.Books(); got != n2 || b.Allocation != before2.Allocation {
		t.Fatalf("a row of a decided hold with another hold open: %d records, %d before; books %+v, before %+v", got, n2, b, before2)
	}
}

// TestARowOfADecidedHoldIsNotAdoptedBesideAnOpenHold: with another hold still
// open keeping the lease's held balance positive, a drain row for a hold the
// owner already decided publishes no second terminal and leaves the books and
// outcome unchanged.
func TestARowOfADecidedHoldIsNotAdoptedBesideAnOpenHold(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 10, false)
	f.admit(t, 10, false)
	if _, err := f.lease.Settle(ctx, a, 4, sum("a")); err != nil {
		t.Fatal(err)
	}
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 15, Estimate: 10,
		DoorRaise: 5, Digest: sum("d1")}, start.Add(time.Second))
	n, before := len(terminals(t, f)), f.lease.Books()
	renew(t, f)
	if got, b := len(terminals(t, f)), f.lease.Books(); got != n || b.Allocation != before.Allocation {
		t.Fatalf("a row of a decided hold beside an open hold: %d records, %d before; books %+v, before %+v", got, n, b, before)
	}
	if out, ok := f.lease.Decided(ctx, a); !ok || out.Kind != record.Settle || out.Charge != 4 {
		t.Fatalf("the decided hold's outcome changed: %+v %v", out, ok)
	}
}

// TestAnAdoptedRefundCarriesItsBoot: a refund's record names the hold's boot
// binding, and no digest.
func TestAnAdoptedRefundCarriesItsBoot(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	a := f.admit(t, 10, false)
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "refund", Estimate: 10,
		Digest: sum("d1")}, start.Add(time.Second))
	renew(t, f)
	if r := lastTerminal(t, f); r.Kind != record.Refund || r.Drain != "d1" || string(r.Boot) != string(boot) || len(r.Digest) != 0 {
		t.Fatalf("the adopted refund: %+v", r)
	}
}

// TestTheReaperReapsAtTheLastSnapshot: a stream's hold whose last
// heartbeat's deadline plus the grace has passed is reaped at that
// heartbeat's snapshot and running charge, with the basis its first brought,
// its full record on the record topic first and named by its digest; not a
// microsecond sooner.
func TestTheReaperReapsAtTheLastSnapshot(t *testing.T) {
	f, _, rec := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 100, true)
	first, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h0"), Usage: 4, Running: 8,
		Basis: []byte("terms")})
	if err != nil {
		t.Fatal(err)
	}
	f.clock.advance(10 * time.Second)
	granted, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h1"), Usage: 10, Running: 20,
		Echoed: first})
	if err != nil {
		t.Fatal(err)
	}
	if !granted.After(first) {
		t.Fatalf("the second heartbeat's deadline %v, the first's %v", granted, first)
	}
	hb := f.log.records(t, "lease-1")[1]
	f.clock.advance(granted.Add(time.Minute - time.Microsecond).Sub(start.Add(10 * time.Second)))
	renewAndReap(t, f)
	if got, _ := rec.published(); len(got) != 0 || len(terminals(t, f)) != 0 {
		t.Fatalf("a reap before its hold was due: %v", got)
	}
	f.clock.advance(time.Microsecond)
	renewAndReap(t, f)
	got, data := rec.published()
	if !slices.Equal(got, []string{a + "/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	digest := sha256.Sum256(data[0])
	if r := lastTerminal(t, f); r.Kind != record.Reap || r.Auth != a || r.Charge != 20 || r.SnapshotSeq != hb.Seq ||
		string(r.Digest) != string(digest[:]) {
		t.Fatalf("the reap: %+v", r)
	}
	var full dueReap
	if err := json.Unmarshal(data[0], &full); err != nil {
		t.Fatal(err)
	}
	want := dueReap{Lease: "lease-1", Auth: a, Estimate: 100, Charge: 20, Deadline: granted.UTC(), GatewaySeq: 2,
		Hash: sum("h1"), Usage: 10, OwnerSeq: hb.Seq, Basis: []byte("terms"), Boot: boot}
	if !reflect.DeepEqual(full, want) {
		t.Fatalf("the reap's full record %+v, want %+v", full, want)
	}
	if b := f.lease.Books(); b.Consumed != 20 || b.Open != 0 {
		t.Fatalf("the books after the reap: %+v", b)
	}
}

// TestTheReaperAdoptsTheHoldsRowFirst: a due hold with a terminal in the
// drain log, which the renewal's read passed by, has it adopted, not
// reaped.
func TestTheReaperAdoptsTheHoldsRowFirst(t *testing.T) {
	f, sp, rec := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 100, true)
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms")}); err != nil {
		t.Fatal(err)
	}
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 30, Estimate: 100,
		Digest: sum("d1")}, start.Add(time.Second))
	f.lease.adopted = start.Add(time.Hour) // the renewal's read is past the row
	f.clock.advance(5 * time.Minute)
	renewAndReap(t, f)
	if got, _ := rec.published(); len(got) != 0 {
		t.Fatalf("a full record for a hold the drain log decided: %v", got)
	}
	if r := lastTerminal(t, f); r.Kind != record.Settle || r.Drain != "d1" || r.Charge != 30 {
		t.Fatalf("the hold's record: %+v", r)
	}
}

// TestAReapWaitsForItsFullRecord: a reap whose full record the record topic
// failed is not decided; the next round reaps.
func TestAReapWaitsForItsFullRecord(t *testing.T) {
	f, _, rec := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 100, true)
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms")}); err != nil {
		t.Fatal(err)
	}
	rec.failing = 1
	f.clock.advance(5 * time.Minute)
	renewAndReap(t, f)
	if ts := terminals(t, f); len(ts) != 0 {
		t.Fatalf("a reap whose full record failed: %+v", ts)
	}
	renewAndReap(t, f)
	if r := lastTerminal(t, f); r.Kind != record.Reap || r.Auth != a {
		t.Fatalf("the reap at the next round: %+v", r)
	}
}

// TestAReapGivesItsFullRecordTheAnswersWait: a full record the topic does not
// acknowledge is waited for as long as any answer is, no less and no more, and
// the reap is then not decided.
func TestAReapGivesItsFullRecordTheAnswersWait(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, _, rec := adoptFixture(t)
		f.owner.cfg.AnswerWait = 700 * time.Millisecond
		ctx := context.Background()
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		f.clock.advance(5 * time.Minute)
		renew(t, f)
		hold := make(chan struct{})
		defer close(hold)
		rec.mu.Lock()
		rec.hold = hold
		rec.mu.Unlock()
		began := time.Now()
		_ = f.owner.Reap(ctx)
		if took := time.Since(began); took != 700*time.Millisecond {
			t.Fatalf("a full record with no acknowledgement was waited for %v, want 700ms", took)
		}
		if got, _ := rec.published(); len(got) != 1 {
			t.Fatalf("the pass published %v", got)
		}
		if ts := terminals(t, f); len(ts) != 0 {
			t.Fatalf("a reap whose full record was not acknowledged: %+v", ts)
		}
	})
}

// TestAHoldWithNoHeartbeatIsNotReaped: it has no snapshot to reap at; a
// stream that never heartbeated, and a request that never streams, wait
// for their end of life (TestAHoldWithNoTerminalIsReleasedAtItsEndOfLife).
func TestAHoldWithNoHeartbeatIsNotReaped(t *testing.T) {
	f, _, rec := adoptFixture(t)
	f.admit(t, 10, true)
	f.admit(t, 10, false)
	f.clock.advance(5 * time.Minute)
	renewAndReap(t, f)
	if got, _ := rec.published(); len(got) != 0 || len(terminals(t, f)) != 0 {
		t.Fatalf("a reap of a hold with no heartbeat: %v", got)
	}
}

// TestAReapAtAMovedSnapshotWaits: a heartbeat after the reaper read the hold
// moves its snapshot; the reap at the old one is not decided.
func TestAReapAtAMovedSnapshotWaits(t *testing.T) {
	f, _, _ := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 100, true)
	first, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms")})
	if err != nil {
		t.Fatal(err)
	}
	due := f.lease.due(start.Add(5*time.Minute), time.Minute)
	if len(due) != 1 {
		t.Fatalf("the due holds: %+v", due)
	}
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 11, Running: 21,
		Echoed: first}); err != nil {
		t.Fatal(err)
	}
	n := len(terminals(t, f))
	if err := f.lease.reap(due[0], sum("full")); err != nil || len(terminals(t, f)) != n {
		t.Fatalf("a reap at a moved snapshot: %v", err)
	}
}

// TestARenewalPastTheCutoffAdoptsBeforeDecidingAgain: a renewal that finds
// its lease past the cutoff leaves it admitting and deciding nothing until
// its drain log is adopted, which a failed read puts off to the next round
// (§4.2); a lease renewed within its cutoff admits on whatever the read.
func TestARenewalPastTheCutoffAdoptsBeforeDecidingAgain(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 10, false)
	s := f.admit(t, 10, true)
	r := f.admit(t, 10, true)
	f.clock.advance(55 * time.Second) // the lease's expiry is a minute away, its cutoff two seconds before
	first := HeartbeatOf{GatewaySeq: 1, Hash: sum("r1"), Usage: 1, Running: 1, Basis: []byte("terms")}
	granted, err := f.lease.Heartbeat(ctx, r, first)
	if err != nil {
		t.Fatal(err)
	}
	f.clock.advance(4 * time.Second)
	if _, err := f.lease.Settle(ctx, a, 15, sum("late")); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("a settle past the cutoff: %v", err)
	}
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 15, Estimate: 10,
		DoorRaise: 5, Digest: sum("late")}, start.Add(59*time.Second))
	sp.failReads = 1
	renew(t, f)
	before, n := f.lease.Books(), len(terminals(t, f))
	if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("an admission before the adoption: %v", err)
	}
	if _, err := f.lease.Refund(ctx, a); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("a refund before the adoption: %v", err)
	}
	if _, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
		Basis: []byte("terms")}); !errors.Is(err, ErrRetry) {
		t.Fatalf("a heartbeat before the adoption: %v", err)
	}
	if _, err := f.lease.Heartbeat(ctx, r, first); !errors.Is(err, ErrRetry) {
		t.Fatalf("a heartbeat's replay before the adoption: %v", err)
	}
	if b := f.lease.Books(); b != before || len(terminals(t, f)) != n {
		t.Fatalf("the books before the adoption: %+v, then %+v", before, b)
	}
	renew(t, f)
	if r := lastTerminal(t, f); r.Kind != record.Settle || r.Auth != a || r.Drain != "d1" || r.Charge != 15 {
		t.Fatalf("the adopted settle: %+v", r)
	}
	if out, err := f.lease.Refund(ctx, a); err != nil || out.Kind != record.Settle || out.Charge != 15 {
		t.Fatalf("a refund after the adoption: %+v %v", out, err)
	}
	if got, err := f.lease.Heartbeat(ctx, r, first); err != nil || !got.Equal(granted) {
		t.Fatalf("a heartbeat's replay after the adoption: %v %v, granted %v", got, err, granted)
	}
	f.admit(t, 1, false)

	f, sp, _ = adoptFixture(t)
	sp.failReads = 1
	renew(t, f)
	f.admit(t, 1, false)
}

// TestAHeartbeatAcknowledgedPastARenewalLeftToAdoptRetries: a heartbeat
// handed over before the cutoff, and acknowledged only after a renewal past
// it failed to read the drain log, answers retry, though the renewed cutoff
// holds the acknowledgement; once the drain log's settle is adopted, the
// hold is decided.
func TestAHeartbeatAcknowledgedPastARenewalLeftToAdoptRetries(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp, _ := adoptFixture(t)
		ctx := context.Background()
		s := f.admit(t, 10, true)
		f.clock.advance(50 * time.Second) // the lease's cutoff is at 58 seconds
		first, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
			Basis: []byte("terms")})
		if err != nil {
			t.Fatal(err)
		}
		f.clock.advance(7900 * time.Millisecond)
		f.log.hold()
		got := make(chan error, 1)
		go func() {
			_, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 2, Running: 2,
				Echoed: first})
			got <- err
		}()
		synctest.Wait()
		if len(f.log.records(t, "lease-1")) != 2 {
			t.Fatal("the second heartbeat's record did not happen")
		}
		f.clock.advance(200 * time.Millisecond)
		sp.appendRow("lease-1", store.DrainRow{AuthorizationID: s, RecordID: "d1", Kind: "settle", Charge: 2, Estimate: 10,
			Digest: sum("late")}, f.clock.Now())
		sp.failReads = 1
		renew(t, f)
		f.log.letGo()
		synctest.Wait()
		select {
		case err := <-got:
			if !errors.Is(err, ErrRetry) {
				t.Fatalf("a heartbeat acknowledged with the drain log left to adopt: %v", err)
			}
		default:
			t.Fatal("the heartbeat did not return after acknowledgement")
		}
		renew(t, f)
		if _, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 2, Running: 2,
			Echoed: first}); !errors.Is(err, ErrDecided) {
			t.Fatalf("its replay once the settle is adopted: %v", err)
		}
	})
}

// TestRenewalRoundsRunOneAtATime: a round waits for the one under way, so
// each reads the drain log from the last one's read.
func TestRenewalRoundsRunOneAtATime(t *testing.T) {
	endsWithinAMinute(t)
	f, sp, _ := adoptFixture(t)
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: "gone", RecordID: "d1", Kind: "refund"}, start.Add(time.Second))
	sp.reading, sp.readGate = make(chan struct{}, 2), make(chan struct{})
	openRead := sync.OnceFunc(func() { close(sp.readGate) })
	defer openRead()
	done := make(chan error, 2)
	go func() { done <- f.owner.Renew(context.Background()) }()
	<-sp.reading
	go func() { done <- f.owner.Renew(context.Background()) }()
	checkRounds := func() {
		t.Helper()
		sp.mu.Lock()
		rounds := len(sp.rounds)
		sp.mu.Unlock()
		if rounds != 1 {
			t.Fatalf("%d rounds renewed while the first read the drain log", rounds)
		}
	}
	waitBlocked(t, "(*Owner).Renew", 1, func() {
		checkRounds()
		select {
		case err := <-done:
			t.Fatalf("a renewal round returned while the first read the drain log: %v", err)
		default:
		}
	})
	checkRounds()
	openRead()
	for range 2 {
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	sp.mu.Lock()
	cursors := slices.Clone(sp.cursors)
	sp.mu.Unlock()
	if len(cursors) != 2 || !cursors[0].IsZero() || !cursors[1].Equal(start.Add(time.Second)) {
		t.Fatalf("the reads' cursors: %v", cursors)
	}
}

// TestStoppingEndsARenewalRound: Stop ends a round's read and returns once
// the round has, though the read takes a while to end; Run ends with the
// owner.
func TestStoppingEndsARenewalRound(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp, _ := adoptFixture(t)
		sp.reading, sp.readsWait, sp.afterCancel = make(chan struct{}, 1), true, time.Minute
		sp.readEnded = make(chan struct{}, 1)
		rctx, rcancel := context.WithCancel(context.Background())
		defer rcancel()
		renewed := make(chan error, 1)
		go func() { renewed <- f.owner.Renew(rctx) }()
		synctest.Wait()
		select {
		case <-sp.reading:
		default:
			t.Fatal("the renewal round did not start reading")
		}
		ran := make(chan struct{})
		go func() {
			f.owner.Run(rctx)
			close(ran)
		}()
		synctest.Wait()
		began := time.Now()
		stopped := make(chan time.Duration, 1)
		go func() {
			f.owner.Stop()
			stopped <- time.Since(began)
		}()
		synctest.Wait()
		select {
		case <-ran:
		default:
			t.Fatal("Run did not end with the owner")
		}
		time.Sleep(2 * time.Minute)
		synctest.Wait()
		select {
		case took := <-stopped:
			if took != time.Minute {
				t.Fatalf("Stop returned after %v, and the read it ended after a minute", took)
			}
		default:
			t.Fatal("Stop did not return once the read unwound")
		}
		select {
		case <-sp.readEnded:
		default:
			t.Fatal("Stop returned while a round's read ran")
		}
		select {
		case <-renewed:
		default:
			t.Fatal("the round did not end")
		}
		if err := f.owner.Renew(context.Background()); err == nil {
			t.Fatal("a round after Stop")
		}
	})
}

// TestAReaperPassHoldsUpNoRenewal: a reap waiting on the record topic holds
// up no renewal round, which runs apart; once acknowledged, it is decided.
func TestAReaperPassHoldsUpNoRenewal(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp, rec := adoptFixture(t)
		ctx := context.Background()
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		f.clock.advance(5 * time.Minute)
		renew(t, f) // renewed past its cutoff: the round adopts, and the lease decides again
		hold := make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		rec.mu.Lock()
		rec.hold = hold
		rec.mu.Unlock()
		reaped := make(chan error, 1)
		go func() { reaped <- f.owner.Reap(ctx) }()
		synctest.Wait()
		if got, _ := rec.published(); len(got) != 1 {
			t.Fatal("the reaper published no full record")
		}
		began := time.Now()
		renew(t, f)
		renew(t, f)
		if took := time.Since(began); took != 0 {
			t.Fatalf("two renewal rounds waited %v beside a reap held on the record topic", took)
		}
		select {
		case err := <-reaped:
			t.Fatalf("the reap ended while held on the record topic: %v", err)
		default:
		}
		sp.mu.Lock()
		rounds := len(sp.rounds)
		sp.mu.Unlock()
		if rounds != 3 {
			t.Fatalf("%d renewal rounds", rounds)
		}
		openHold()
		synctest.Wait()
		select {
		case err := <-reaped:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the reap did not end after acknowledgement")
		}
		if r := lastTerminal(t, f); r.Kind != record.Reap || r.Auth != a {
			t.Fatalf("the reap once acknowledged: %+v", r)
		}
	})
}

// TestARaiseTheAllocationCannotHoldIsNotAdopted: a drain-log row whose
// raise would take the lease's allocation past what an int64 holds is not
// adopted: the hold stays open, the allocation and the cursor as they were.
func TestARaiseTheAllocationCannotHoldIsNotAdopted(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	a, b, c := f.admit(t, 1, false), f.admit(t, 998, false), f.admit(t, 1, false)
	if _, err := f.lease.Settle(ctx, a, math.MaxInt64-999, sum("a")); err != nil {
		t.Fatal(err)
	}
	if _, err := f.lease.Refund(ctx, b); err != nil {
		t.Fatal(err)
	}
	before := f.lease.Books()
	if before.Allocation != math.MaxInt64 {
		t.Fatalf("the allocation after the settle: %+v", before)
	}
	sp.appendRow("lease-1", store.DrainRow{AuthorizationID: c, RecordID: "d1", Kind: "settle", Charge: 2, Estimate: 1,
		DoorRaise: 1, Digest: sum("d1")}, start.Add(time.Second))
	n := len(terminals(t, f))
	renew(t, f)
	renew(t, f)
	got := f.lease.Books()
	got.NextSeq = before.NextSeq // the rounds' checkpoints
	if got != before || len(terminals(t, f)) != n {
		t.Fatalf("a raise past an int64: books %+v, before %+v; %d records, %d before", got, before,
			len(terminals(t, f)), n)
	}
	sp.mu.Lock()
	cursors := slices.Clone(sp.cursors)
	sp.mu.Unlock()
	if len(cursors) != 2 || !cursors[1].IsZero() {
		t.Fatalf("the reads' cursors: %v", cursors)
	}
}

// TestTheReaperSkipsALeaseThatDecidesNothing: a lease past its cutoff, or
// one a renewal found past its cutoff whose drain log is not yet adopted,
// is not reaped: its due hold's full record is not even published.
func TestTheReaperSkipsALeaseThatDecidesNothing(t *testing.T) {
	ctx := context.Background()
	dueHold := func(f *fixture) {
		t.Helper()
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
	}
	f, _, rec := adoptFixture(t)
	dueHold(f)
	f.clock.advance(5 * time.Minute) // past the deadline and grace, and the lease's cutoff
	if err := f.owner.Reap(ctx); err != nil {
		t.Fatal(err)
	}
	if got, _ := rec.published(); len(got) != 0 || len(terminals(t, f)) != 0 {
		t.Fatalf("a lease past its cutoff reaped: %v", got)
	}

	f, sp, rec := adoptFixture(t)
	dueHold(f)
	f.clock.advance(5 * time.Minute)
	sp.failReads = 1
	renew(t, f) // renewed past its cutoff; its drain log's read fails
	if err := f.owner.Reap(ctx); err != nil {
		t.Fatal(err)
	}
	if got, _ := rec.published(); len(got) != 0 || len(terminals(t, f)) != 0 {
		t.Fatalf("a lease whose drain log is not adopted reaped: %v", got)
	}
	renewAndReap(t, f)
	if r := lastTerminal(t, f); r.Kind != record.Reap {
		t.Fatalf("the reap once the drain log is adopted: %+v", r)
	}
}

// TestReaperPassesRunOneAtATime: a pass waits for the one under way, so a
// hold due once is published once.
func TestReaperPassesRunOneAtATime(t *testing.T) {
	endsWithinAMinute(t)
	f, _, rec := adoptFixture(t)
	f.owner.cfg.AnswerWait = time.Hour
	ctx := context.Background()
	a := f.admit(t, 100, true)
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms")}); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(5 * time.Minute)
	renew(t, f)
	hold, begun := make(chan struct{}), make(chan struct{}, 2)
	openHold := sync.OnceFunc(func() { close(hold) })
	defer openHold()
	rec.mu.Lock()
	rec.hold, rec.begun = hold, begun
	rec.mu.Unlock()
	done := make(chan error, 2)
	go func() { done <- f.owner.Reap(ctx) }()
	select {
	case <-begun:
	case <-time.After(time.Minute):
		t.Fatal("the first pass published nothing")
	}
	go func() { done <- f.owner.Reap(ctx) }()
	checkPublished := func() {
		t.Helper()
		if got, _ := rec.published(); len(got) != 1 {
			t.Fatalf("two passes at once published %v", got)
		}
	}
	waitBlocked(t, "(*Owner).Reap", 1, func() {
		checkPublished()
		select {
		case err := <-done:
			t.Fatalf("a reaper pass returned while the first was held: %v", err)
		default:
		}
	})
	checkPublished()
	openHold()
	for range 2 {
		if err := <-done; err != nil {
			t.Fatal(err)
		}
	}
	if got, _ := rec.published(); len(got) != 1 {
		t.Fatalf("a hold due once published %v", got)
	}
}

// TestStoppingEndsAReaperPass: Stop ends a pass waiting on the record topic
// at once, though its wait is long, and returns once the pass has.
func TestStoppingEndsAReaperPass(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, _, rec := adoptFixture(t)
		f.owner.cfg.AnswerWait = time.Hour
		ctx := context.Background()
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		f.clock.advance(5 * time.Minute)
		renew(t, f)
		hold, afterHold := make(chan struct{}), make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		openAfterHold := sync.OnceFunc(func() { close(afterHold) })
		defer openHold()
		defer openAfterHold()
		rec.mu.Lock()
		rec.hold, rec.afterHold = hold, afterHold
		rec.cancelled, rec.waited = make(chan struct{}, 1), make(chan struct{}, 1)
		rec.mu.Unlock()
		reaped := make(chan error, 1)
		go func() { reaped <- f.owner.Reap(ctx) }()
		synctest.Wait()
		if got, _ := rec.published(); len(got) != 1 {
			t.Fatal("the pass published nothing")
		}
		stopped := make(chan struct{})
		go func() {
			f.owner.Stop()
			close(stopped)
		}()
		synctest.Wait()
		select {
		case <-rec.cancelled:
		default:
			t.Fatal("Stop did not end the pass's wait at once")
		}
		time.Sleep(time.Minute)
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("Stop returned while a pass waited on the record topic")
		default:
		}
		began := time.Now()
		openAfterHold()
		synctest.Wait()
		select {
		case <-stopped:
		default:
			t.Fatal("Stop did not return once the pass unwound")
		}
		if took := time.Since(began); took != 0 {
			t.Fatalf("Stop waited %v after the pass unwound", took)
		}
		select {
		case <-rec.waited:
		default:
			t.Fatal("Stop returned while a pass waited on the record topic")
		}
		select {
		case <-reaped:
		default:
			t.Fatal("the pass did not end")
		}
	})
}

// TestAReapUnderWayWhenAdoptionIsLeftDecidesNothing: a reap waiting on the
// record topic when a renewal finds its lease past the cutoff and fails to
// read its drain log decides nothing once acknowledged; the next round
// adopts the hold's row from the drain log.
func TestAReapUnderWayWhenAdoptionIsLeftDecidesNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp, rec := adoptFixture(t)
		ctx := context.Background()
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		renew(t, f) // the lease expires at start+10m
		f.clock.advance(2 * time.Minute)
		hold := make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		rec.mu.Lock()
		rec.hold = hold
		rec.mu.Unlock()
		reaped := make(chan error, 1)
		go func() { reaped <- f.owner.Reap(ctx) }()
		synctest.Wait()
		if got, _ := rec.published(); len(got) != 1 {
			t.Fatal("the reap published no full record")
		}
		f.clock.advance(9 * time.Minute) // past the cutoff
		sp.appendRow("lease-1", store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 90, Estimate: 100,
			Digest: sum("d1")}, start.Add(11*time.Minute))
		sp.mu.Lock()
		sp.expiry, sp.failReads = start.Add(30*time.Minute), 1
		sp.mu.Unlock()
		renew(t, f) // renewed past its cutoff; its drain log's read fails
		openHold()
		synctest.Wait()
		select {
		case err := <-reaped:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the reap did not end after acknowledgement")
		}
		if ts := terminals(t, f); len(ts) != 0 {
			t.Fatalf("a reap decided with the drain log left to adopt: %+v", ts)
		}
		renew(t, f)
		if r := lastTerminal(t, f); r.Kind != record.Settle || r.Drain != "d1" || r.Charge != 90 {
			t.Fatalf("the hold's row adopted: %+v", r)
		}
	})
}

// TestHeartbeatBetweenDueAndReapBothDirections verifies that a heartbeat
// arriving between due() and reap() stops the stale reap and moves the final
// reap snapshot to HB2 in R2->R1 (clear), R1->R2 (populate), and R2->R2
// (replace) directions.
func TestHeartbeatBetweenDueAndReapBothDirections(t *testing.T) {
	ctx := context.Background()
	c1 := record.Counts{InputTokens: 1, OutputTokens: 2}
	c2 := record.Counts{InputTokens: 3, OutputTokens: 4}
	cases := []struct {
		name     string
		hb1C     *record.Counts
		hb1E     string
		hb2C     *record.Counts
		hb2E     string
		wantKeys bool
	}{
		{"r2_to_r1", &c1, "ep-1", nil, "", false},
		{"r1_to_r2", nil, "", &c2, "ep-2", true},
		{"r2_to_r2", &c1, "ep-1", &c2, "ep-1", true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			f, sp, rec := adoptFixture(t, func(c *Config) { c.RecordFullHeartbeat = true })
			sp.expiry = start.Add(2 * time.Hour)
			a := f.admit(t, 100, true)
			d1, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20, Basis: []byte("terms"),
				Counts: tc.hb1C.Clone(), Endpoint: tc.hb1E,
			})
			if err != nil {
				t.Fatal(err)
			}
			due1 := f.lease.due(start.Add(5*time.Minute), time.Minute)
			if len(due1) != 1 || due1[0].OwnerSeq != 1 {
				t.Fatalf("due1: %+v", due1)
			}
			checkPair(t, "due1", due1[0].Counts, due1[0].Endpoint, tc.hb1C, tc.hb1E)

			if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{
				GatewaySeq: 2, Hash: sum("h2"), Usage: 20, Running: 35, Echoed: d1,
				Counts: tc.hb2C.Clone(), Endpoint: tc.hb2E,
			}); err != nil {
				t.Fatal(err)
			}
			if err := f.lease.reap(due1[0], sum("stale-full")); err != nil {
				t.Fatal(err)
			}
			if ts := terminals(t, f); len(ts) != 0 {
				t.Fatalf("stale reap was decided after HB2: %+v", ts)
			}
			gc, ge := holdPair(f.lease, a)
			checkPair(t, "hold after ignored reap", gc, ge, tc.hb2C, tc.hb2E)

			var hb2Seq int64
			for _, r := range f.log.records(t, "lease-1") {
				if r.Kind == record.Heartbeat && r.Snapshot.GatewaySeq == 2 {
					hb2Seq = r.Seq
				}
			}
			f.clock.advance(5 * time.Minute)
			renewAndReap(t, f)
			_, fulls := rec.published()
			if len(fulls) != 1 {
				t.Fatalf("got %d full records, want 1", len(fulls))
			}
			var full dueReap
			if err := json.Unmarshal(fulls[0], &full); err != nil {
				t.Fatal(err)
			}
			if full.OwnerSeq != hb2Seq {
				t.Fatalf("reaped OwnerSeq=%d, want %d", full.OwnerSeq, hb2Seq)
			}
			checkPair(t, "final dueReap", full.Counts, full.Endpoint, tc.hb2C, tc.hb2E)
			var m map[string]json.RawMessage
			if err := json.Unmarshal(fulls[0], &m); err != nil {
				t.Fatal(err)
			}
			_, hasC := m["counts"]
			_, hasE := m["endpoint"]
			if hasC != tc.wantKeys || hasE != tc.wantKeys {
				t.Fatalf("final dueReap counts=%v endpoint=%v, want %v: %s", hasC, hasE, tc.wantKeys, fulls[0])
			}
			var wantSnap *record.ReapSnapshot
			if tc.hb2C != nil {
				wantSnap = &record.ReapSnapshot{Counts: *tc.hb2C, Endpoint: tc.hb2E, Charge: 35}
			}
			out, err := f.lease.Settle(ctx, a, 1, sum("late"))
			assertReapOutcome(t, "final outcome", out, err, 35, false, ptrInt64(hb2Seq), wantSnap)
		})
	}
}

// TestAReapPastTheCutoffDecidesNothing checks that a reap whose full record
// finishes publishing after the lease passes its cutoff issues no reap record.
func TestAReapPastTheCutoffDecidesNothing(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, _, rec := adoptFixture(t)
		ctx := context.Background()
		a := f.admit(t, 100, true)
		if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
			Basis: []byte("terms")}); err != nil {
			t.Fatal(err)
		}
		renew(t, f)
		f.clock.advance(2 * time.Minute)
		hold := make(chan struct{})
		openHold := sync.OnceFunc(func() { close(hold) })
		defer openHold()
		rec.mu.Lock()
		rec.hold = hold
		rec.mu.Unlock()
		reaped := make(chan error, 1)
		go func() { reaped <- f.owner.Reap(ctx) }()
		synctest.Wait()
		if got, _ := rec.published(); len(got) != 1 {
			t.Fatal("the reap published no full record")
		}
		f.clock.advance(9 * time.Minute)
		openHold()
		synctest.Wait()
		select {
		case err := <-reaped:
			if err != nil {
				t.Fatal(err)
			}
		default:
			t.Fatal("the reap did not end after acknowledgement")
		}
		if ts := terminals(t, f); len(ts) != 0 {
			t.Fatalf("a reap decided past the cutoff: %+v", ts)
		}
	})
}

// TestADecidedHoldIsNotReaped checks that a settled heartbeated hold is not
// reaped once its heartbeat deadline and grace pass.
func TestADecidedHoldIsNotReaped(t *testing.T) {
	f, _, rec := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 100, true)
	_ = f.admit(t, 100, false)
	if _, err := f.lease.Heartbeat(ctx, a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10, Running: 20,
		Basis: []byte("terms")}); err != nil {
		t.Fatal(err)
	}
	if _, err := f.lease.Settle(ctx, a, 25, sum("s1")); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(2 * time.Minute)
	renewAndReap(t, f)
	if got, _ := rec.published(); len(got) != 0 {
		t.Fatalf("published reap full record for a settled hold: %v", got)
	}
	if ts := terminals(t, f); len(ts) != 1 || ts[0].Kind != record.Settle {
		t.Fatalf("terminals after reap pass: %+v", ts)
	}
}

// TestAdoptionSkipsALeasePastTheCutoff checks that neither adoptDrain nor adopt
// issues an adopted terminal once the lease passes its cutoff.
func TestAdoptionSkipsALeasePastTheCutoff(t *testing.T) {
	f, sp, _ := adoptFixture(t)
	ctx := context.Background()
	a := f.admit(t, 10, false)
	row := store.DrainRow{AuthorizationID: a, RecordID: "d1", Kind: "settle", Charge: 15, Estimate: 10,
		DoorRaise: 5, Digest: sum("d1")}
	sp.appendRow("lease-1", row, start.Add(time.Second))
	f.clock.advance(5 * time.Minute)
	f.owner.adoptDrain(ctx, f.lease)
	sp.mu.Lock()
	reads := len(sp.cursors)
	sp.mu.Unlock()
	if reads != 0 {
		t.Fatalf("adoptDrain read the drain log %d times past the cutoff", reads)
	}
	before := f.lease.Books()
	if err := f.lease.adopt(row); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("adopt past the cutoff returned %v, want ErrPastCutoff", err)
	}
	if ts := terminals(t, f); len(ts) != 0 || f.lease.Books() != before {
		t.Fatalf("adopt past the cutoff changed state: terminals=%+v books=%+v", ts, f.lease.Books())
	}
}
