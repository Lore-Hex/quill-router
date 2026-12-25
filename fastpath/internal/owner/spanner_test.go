package owner

import (
	"context"
	"errors"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// fakeSpanner is the store as an owner sees it: each round's renewals,
// which a lease takes, at the expiry the fake answers, or is refused; each
// shortfall write tried, which can fail, be held, or be refused; and each
// draining write.
type fakeSpanner struct {
	mu           sync.Mutex
	expiry       time.Time
	refuse       map[string]bool
	rounds       [][]string
	writes       []int64
	landed       []int64
	failWrites   int
	refuseWrites bool
	gate         chan struct{}
	drained      []string
	// drainGate holds a draining write until closed; one cancelled takes
	// afterCancel to return, and drainReturned is closed once it has.
	// drainBegun, when set, is told when a held write begins.
	drainGate     chan struct{}
	afterCancel   time.Duration
	drainReturned chan struct{}
	drainBegun    chan struct{}
	// drainHold, when set, holds a cancelled draining write until closed;
	// drainCancelled, when set, is closed as that write's context ends.
	drainHold, drainCancelled chan struct{}
	// grants are the grants asked for; refuseGrants refuses them, grantGate
	// holds them until closed, through a cancellation when deaf; lostGrants
	// grants that many and loses their answers.
	grants       []store.GrantRequest
	refuseGrants bool
	// grantRefusal is the refusal refuseGrants answers; empty, the
	// allowance's. grantHeadroom is the headroom it reports.
	grantRefusal  store.Refusal
	grantHeadroom int64
	grantGate     chan struct{}
	deaf          bool
	lostGrants    int
	// drain is each lease's drain log, and cursors are the cursors its
	// reads were given, in order. failReads fails that many reads; a read
	// tells reading it began, if set, then waits for readGate to close, or,
	// with readsWait, for its context to end, and returns afterCancel later.
	drain     map[string][]store.DrainRow
	cursors   []time.Time
	failReads int
	reading   chan struct{}
	readGate  chan struct{}
	readsWait bool
	// readEnded, when set, hears of each such read's end.
	readEnded chan struct{}
	// debt marks workspaces in debt; debtCalls records each InDebt call's
	// workspace list; failDebt fails that many InDebt calls; debtReading,
	// debtGate and debtWaitCancel synchronize a blocked debt read in tests.
	debt           map[string]bool
	debtCalls      [][]string
	failDebt       int
	debtReading    chan struct{}
	debtGate       chan struct{}
	debtWaitCancel bool
}

func (f *fakeSpanner) Grant(ctx context.Context, req store.GrantRequest) (store.GrantResult, error) {
	f.mu.Lock()
	f.grants = append(f.grants, req)
	gate, deaf := f.grantGate, f.deaf
	f.mu.Unlock()
	if gate != nil {
		cancelled := ctx.Done()
		if deaf {
			cancelled = nil
		}
		select {
		case <-gate:
		case <-cancelled:
			return store.GrantResult{}, ctx.Err()
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.refuseGrants {
		if f.grantRefusal != "" {
			return store.GrantResult{Refused: f.grantRefusal, Headroom: f.grantHeadroom}, nil
		}
		return store.GrantResult{Refused: store.RefusedAllowance, Headroom: f.grantHeadroom}, nil
	}
	if f.lostGrants > 0 {
		f.lostGrants--
		return store.GrantResult{}, errors.New("the answer was lost")
	}
	return store.GrantResult{Expiry: f.expiry}, nil
}

func (f *fakeSpanner) granted() []store.GrantRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.grants)
}

func newFakeSpanner() *fakeSpanner {
	return &fakeSpanner{refuse: map[string]bool{}, drain: map[string][]store.DrainRow{}, debt: map[string]bool{}}
}

// appendRow adds a front door's row to a lease's drain log, committed at
// at.
func (f *fakeSpanner) appendRow(lease string, row store.DrainRow, at time.Time) {
	f.mu.Lock()
	defer f.mu.Unlock()
	row.CommitTS = at
	f.drain[lease] = append(f.drain[lease], row)
}

func (f *fakeSpanner) ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error) {
	f.mu.Lock()
	reading, gate, wait := f.reading, f.readGate, f.readsWait
	f.mu.Unlock()
	if reading != nil {
		reading <- struct{}{}
	}
	if gate != nil {
		<-gate
	}
	if wait {
		<-ctx.Done()
		f.mu.Lock()
		after, ended := f.afterCancel, f.readEnded
		f.mu.Unlock()
		time.Sleep(after)
		if ended != nil {
			ended <- struct{}{}
		}
		return nil, time.Time{}, ctx.Err()
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.cursors = append(f.cursors, cursor)
	if f.failReads > 0 {
		f.failReads--
		return nil, time.Time{}, errors.New("the read failed")
	}
	read := cursor
	var out []store.DrainRow
	for _, r := range f.drain[ref.LeaseID] {
		if r.CommitTS.After(cursor) {
			out = append(out, r)
		}
		if r.CommitTS.After(read) {
			read = r.CommitTS
		}
	}
	return out, read, nil
}

func (f *fakeSpanner) ReadHoldDrainRows(ctx context.Context, ref store.LeaseRef, authorization string) ([]store.DrainRow, time.Time, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out []store.DrainRow
	for _, r := range f.drain[ref.LeaseID] {
		if r.AuthorizationID == authorization {
			out = append(out, r)
		}
	}
	return out, time.Time{}, nil
}

func (f *fakeSpanner) Renew(ctx context.Context, owner store.Owner, refs []store.LeaseRef) ([]store.RenewResult, time.Time, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	var round []string
	out := make([]store.RenewResult, len(refs))
	for i, ref := range refs {
		round = append(round, ref.LeaseID)
		out[i] = store.RenewResult{Ref: ref, Renewed: !f.refuse[ref.LeaseID]}
		if out[i].Renewed {
			out[i].Expiry = f.expiry
		}
	}
	f.rounds = append(f.rounds, round)
	return out, f.expiry, nil
}

func (f *fakeSpanner) ShortfallWrite(ctx context.Context, owner store.Owner, ref store.LeaseRef, total int64) (store.ShortfallResult, error) {
	f.mu.Lock()
	f.writes = append(f.writes, total)
	gate := f.gate
	f.mu.Unlock()
	if gate != nil {
		select {
		case <-gate:
		case <-ctx.Done():
			return store.ShortfallResult{}, ctx.Err()
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	switch {
	case f.refuseWrites:
		return store.ShortfallResult{Refused: store.RefusedClosed}, nil
	case f.failWrites > 0:
		f.failWrites--
		return store.ShortfallResult{}, errors.New("unavailable")
	}
	f.landed = append(f.landed, total)
	return store.ShortfallResult{}, nil
}

func (f *fakeSpanner) OwnerMarkDraining(ctx context.Context, owner store.Owner, ref store.LeaseRef) (bool, time.Time, error) {
	f.mu.Lock()
	gate, afterCancel, returned, hold, begun := f.drainGate, f.afterCancel, f.drainReturned, f.drainHold, f.drainBegun
	cancelled := f.drainCancelled
	f.mu.Unlock()
	if gate != nil {
		if begun != nil {
			select {
			case begun <- struct{}{}:
			default:
			}
		}
		select {
		case <-gate:
		case <-ctx.Done():
			if cancelled != nil {
				close(cancelled)
			}
			if hold != nil {
				<-hold
			}
			time.Sleep(afterCancel)
			if returned != nil {
				close(returned)
			}
			return false, time.Time{}, ctx.Err()
		}
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.drained = append(f.drained, ref.LeaseID)
	return true, time.Time{}, nil
}

func (f *fakeSpanner) state() (rounds [][]string, writes, landed []int64, drained []string) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.rounds), slices.Clone(f.writes), slices.Clone(f.landed), slices.Clone(f.drained)
}

func (f *fakeSpanner) InDebt(ctx context.Context, workspaces []string) (map[string]bool, error) {
	f.mu.Lock()
	reading, gate, wait := f.debtReading, f.debtGate, f.debtWaitCancel
	f.mu.Unlock()
	if reading != nil {
		reading <- struct{}{}
	}
	if gate != nil {
		select {
		case <-gate:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	if wait {
		<-ctx.Done()
		return nil, ctx.Err()
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	f.debtCalls = append(f.debtCalls, slices.Clone(workspaces))
	if f.failDebt > 0 {
		f.failDebt--
		return nil, errors.New("debt read failed")
	}
	out := make(map[string]bool, len(workspaces))
	for _, ws := range workspaces {
		out[ws] = f.debt[ws]
	}
	return out, nil
}

func (f *fakeSpanner) debtReadCalls() [][]string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.debtCalls)
}

func spannerFixture(t *testing.T, allocation int64, overrun func(int64) int64, changes ...func(*Config)) (*fixture,
	*fakeSpanner) {
	t.Helper()
	sp := newFakeSpanner()
	sp.expiry = start.Add(10 * time.Minute)
	f := newFixture(t, allocation, overrun, append([]func(*Config){func(c *Config) {
		c.Spanner, c.Node, c.RenewEvery, c.Window, c.KeyStatus = sp, "owner-1", time.Hour, 30*time.Second, 7
	}}, changes...)...)
	return f, sp
}

func (f *fixture) lastRecord(t *testing.T) record.Record {
	t.Helper()
	recs := f.log.records(t, "lease-1")
	if len(recs) == 0 {
		t.Fatal("no record")
	}
	return recs[len(recs)-1]
}

// TestARenewalTakesSpannersExpiry: the lease's cutoff moves to the expiry
// Spanner answered, not one from the owner's clock.
func TestARenewalTakesSpannersExpiry(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	f.clock.advance(57 * time.Second)
	if err := f.owner.Renew(context.Background()); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(5 * time.Second) // past the grant's cutoff, before the renewed one
	f.admit(t, 1, false)
	f.lease.mu.Lock()
	expiry := f.lease.expiry
	f.lease.mu.Unlock()
	if !expiry.Equal(sp.expiry) {
		t.Fatalf("the lease's expiry is %v, and Spanner answered %v", expiry, sp.expiry)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 || !slices.Equal(rounds[0], []string{"lease-1"}) {
		t.Fatalf("the renewals: %v", rounds)
	}
}

// TestEachRenewalPublishesACheckpoint: the lease's consumed, over the
// terminals before it and not what they free while unacknowledged, its open
// holds' count, sum and latest end of life, and the key-status version;
// nothing returned while it admits.
func TestEachRenewalPublishesACheckpoint(t *testing.T) {
	f, _ := spannerFixture(t, 100_000, nil)
	ctx := context.Background()
	a := f.admit(t, 100, false)
	var held int64
	for i := 1; i <= 20; i++ {
		f.clock.advance(time.Second)
		f.admit(t, int64(10*i), false)
		held += int64(10 * i)
	}
	f.log.hold()
	settled := make(chan error, 1)
	go func() {
		_, err := f.lease.Settle(ctx, a, 30, sum("a"))
		settled <- err
	}()
	waitFor(t, "the settle's record", func() bool { return len(f.log.records(t, "lease-1")) == 1 })
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	f.log.letGo()
	if err := <-settled; err != nil {
		t.Fatal(err)
	}
	r := f.lastRecord(t)
	want := record.CheckpointOf{Consumed: 30, Open: 20, OpenSum: held, LatestEnd: start.Add(20*time.Second + time.Hour),
		KeyStatus: 7}
	if r.Kind != record.Checkpoint || r.Seq != 2 || *r.Checkpoint != want {
		t.Fatalf("the checkpoint: %+v %+v, want %+v", r, r.Checkpoint, want)
	}
	if b := f.lease.Books(); b.Allocation != 100_000 {
		t.Fatalf("a checkpoint while admitting moved the allocation: %+v", b)
	}
}

// TestAClosingLeaseReturnsItsFreeRoomAndFinishes: a lease that admits
// nothing more returns its free room in its next checkpoint, keeping its
// open holds and their buffer; once none is open its final checkpoint, once
// acknowledged, is followed by the draining write, and the owner lets it go.
func TestAClosingLeaseReturnsItsFreeRoomAndFinishes(t *testing.T) {
	f, sp := spannerFixture(t, 1000, func(e int64) int64 { return e / 10 })
	ctx := context.Background()
	a := f.admit(t, 200, false) // held 200, its buffer 20
	f.lease.Close()
	if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrClosing) {
		t.Fatalf("an admission under a closing lease: %v", err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if r := f.lastRecord(t); r.Checkpoint == nil || r.Checkpoint.Return != 780 || r.Checkpoint.Final {
		t.Fatalf("the closing lease's checkpoint: %+v", r)
	}
	if b := f.lease.Books(); b.Allocation != 220 || b.Free() != 0 {
		t.Fatalf("the books after the return: %+v", b)
	}
	if _, err := f.lease.Settle(ctx, a, 150, sum("a")); err != nil {
		t.Fatal(err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	r := f.lastRecord(t)
	if want := (record.CheckpointOf{Consumed: 150, KeyStatus: 7, Return: 70, Final: true}); r.Checkpoint == nil ||
		*r.Checkpoint != want {
		t.Fatalf("the final checkpoint: %+v, want %+v", r.Checkpoint, want)
	}
	waitFor(t, "the lease let go", func() bool {
		_, held := f.owner.Lease("lease-1")
		return !held
	})
	if _, _, _, drained := sp.state(); !slices.Equal(drained, []string{"lease-1"}) {
		t.Fatalf("the draining writes: %v", drained)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if n := len(f.log.records(t, "lease-1")); n != 3 {
		t.Fatalf("%d records, and the final checkpoint was the last", n)
	}
}

// TestAFinalCheckpointWaitsForItsAcknowledgement: the draining write follows
// the final checkpoint's acknowledgement, not its hand-over.
func TestAFinalCheckpointWaitsForItsAcknowledgement(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	f.lease.Close()
	f.log.hold()
	if err := f.owner.Renew(context.Background()); err != nil {
		t.Fatal(err)
	}
	time.Sleep(50 * time.Millisecond)
	if _, _, _, drained := sp.state(); len(drained) != 0 {
		t.Fatal("the lease was marked draining before its final checkpoint was acknowledged")
	}
	f.log.letGo()
	waitFor(t, "the draining write", func() bool {
		_, _, _, drained := sp.state()
		return len(drained) == 1
	})
}

// TestARefusedRenewalDropsTheLease: a lease that takes no renewal is
// draining, revoked or another process's, and the owner stops using it at
// once (LeaseLifecycle's OwnerDrops): it holds it no more, publishes nothing
// for it, renews it no more, and answers a terminal under it past_cutoff and
// a heartbeat retry.
func TestARefusedRenewalDropsTheLease(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	ctx := context.Background()
	a, s := f.admit(t, 100, false), f.admit(t, 100, true)
	sp.mu.Lock()
	sp.refuse["lease-1"] = true
	sp.mu.Unlock()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if _, held := f.owner.Lease("lease-1"); held {
		t.Fatal("a lease whose renewal was refused is still held")
	}
	if _, err := f.lease.Settle(ctx, a, 10, sum("a")); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("a settle under a dropped lease: %v", err)
	}
	if _, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
		Basis: []byte("terms")}); !errors.Is(err, ErrRetry) {
		t.Fatalf("a heartbeat under a dropped lease: %v", err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("a dropped lease renewed again: %v", rounds)
	}
	if n := len(f.log.records(t, "lease-1")); n != 0 {
		t.Fatalf("%d records under a dropped lease", n)
	}
}

// TestAStoppedOwnerTakesNoLease: Stop lets every lease go, and a Take after
// it, its writer cancelled, is refused.
func TestAStoppedOwnerTakesNoLease(t *testing.T) {
	f, _ := spannerFixture(t, 1000, nil)
	f.owner.Stop()
	if _, err := f.owner.Take("lease-2", "ws-1", 100, start.Add(time.Minute)); err == nil {
		t.Fatal("a stopped owner took a lease")
	}
}

// TestTheShortfallWriterStoresEachTotal: one write in flight per lease; a
// shortfall that arises meanwhile waits, and the next write carries the total
// as it then stands; a failed write is retried until it lands; a refused one
// ends the writer.
func TestTheShortfallWriterStoresEachTotal(t *testing.T) {
	f, sp := spannerFixture(t, 100, nil)
	ctx := context.Background()
	a, b, c, d := f.admit(t, 25, false), f.admit(t, 25, false), f.admit(t, 25, false), f.admit(t, 25, false)
	settle := func(auth string, charge int64) int64 {
		t.Helper()
		if _, err := f.lease.Settle(ctx, auth, charge, sum(auth)); err != nil {
			t.Fatal(err)
		}
		return f.lease.Books().Shortfall
	}
	sp.mu.Lock()
	sp.gate = make(chan struct{})
	sp.mu.Unlock()
	first := settle(a, 90)
	waitFor(t, "the first write", func() bool {
		_, writes, _, _ := sp.state()
		return len(writes) == 1
	})
	second := settle(b, 40)
	time.Sleep(20 * time.Millisecond)
	if _, writes, _, _ := sp.state(); !slices.Equal(writes, []int64{first}) {
		t.Fatalf("writes while one is in flight: %v", writes)
	}
	sp.mu.Lock()
	sp.failWrites = 2
	close(sp.gate)
	sp.gate = nil
	sp.mu.Unlock()
	waitFor(t, "the total stored", func() bool {
		_, _, landed, _ := sp.state()
		return slices.Equal(landed, []int64{second})
	})
	// The held write failed, and the retries carry the total as it stands.
	if _, writes, _, _ := sp.state(); !slices.Equal(writes, []int64{first, second, second}) {
		t.Fatalf("the writes: %v", writes)
	}
	sp.mu.Lock()
	sp.refuseWrites = true
	sp.mu.Unlock()
	third := settle(c, 60)
	waitFor(t, "the refused write", func() bool {
		_, writes, _, _ := sp.state()
		return len(writes) == 4
	})
	if fourth := settle(d, 50); fourth <= third {
		t.Fatalf("the last settle raised the total from %d to %d", third, fourth)
	}
	time.Sleep(3 * firstBackoff)
	if _, writes, _, _ := sp.state(); !slices.Equal(writes, []int64{first, second, second, third}) {
		t.Fatalf("writes after a refusal: %v", writes)
	}
}

// TestATotalRaisedDuringAWriteIsWrittenNext: a write that lands stores the
// total it carried, not one raised while it was in flight; the next write
// carries that.
func TestATotalRaisedDuringAWriteIsWrittenNext(t *testing.T) {
	f, sp := spannerFixture(t, 100, nil)
	ctx := context.Background()
	a, b := f.admit(t, 50, false), f.admit(t, 50, false)
	sp.mu.Lock()
	sp.gate = make(chan struct{})
	sp.mu.Unlock()
	if _, err := f.lease.Settle(ctx, a, 80, sum(a)); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the write of 30", func() bool {
		_, writes, _, _ := sp.state()
		return slices.Equal(writes, []int64{30})
	})
	if _, err := f.lease.Settle(ctx, b, 90, sum(b)); err != nil {
		t.Fatal(err)
	}
	if got := f.lease.Books().Shortfall; got != 70 {
		t.Fatalf("the shortfall total after both settles: %d", got)
	}
	sp.mu.Lock()
	close(sp.gate)
	sp.gate = nil
	sp.mu.Unlock()
	waitFor(t, "both totals stored", func() bool {
		_, _, landed, _ := sp.state()
		return slices.Equal(landed, []int64{30, 70})
	})
	if _, writes, _, _ := sp.state(); !slices.Equal(writes, []int64{30, 70}) {
		t.Fatalf("the writes: %v", writes)
	}
}

// TestALeaseWhosePublishesFailIsNotRenewed: once its publishes have failed
// for longer than the expiry window, the owner stops renewing the lease; it
// expires and drains, and past its cutoff the owner lets it go.
func TestALeaseWhosePublishesFailIsNotRenewed(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	ctx := context.Background()
	a := f.admit(t, 100, false)
	f.log.fail("lease-1", 1_000_000)
	go func() { _, _ = f.lease.Settle(ctx, a, 10, sum("a")) }()
	waitFor(t, "the failure", func() bool {
		_, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot})
		return errors.Is(err, ErrPublishing)
	})
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	f.clock.advance(31 * time.Second)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("renewals of a lease failing past the window: %v", rounds)
	}
	if _, held := f.owner.Lease("lease-1"); !held {
		t.Fatal("let go before its cutoff")
	}
	f.clock.advance(10 * time.Minute)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if _, held := f.owner.Lease("lease-1"); held {
		t.Fatal("a lease not renewed and past its cutoff is still held")
	}
}

// TestAWorkspaceOffsLeaseIsNotRenewed: while the switch does not enable the
// lease's workspace, as when the node's copy of it has aged out, the owner
// leaves the lease out of its renewal rounds and closes it, serving its
// hold; on again, the lease admits nothing, though no renewal has told the
// owner whether it was revoked meanwhile, and it is renewed again; off past
// the cutoff, it is let go.
func TestAWorkspaceOffsLeaseIsNotRenewed(t *testing.T) {
	var off atomic.Bool
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Enabled = func(string) bool { return !off.Load() } })
	ctx := context.Background()
	f.admit(t, 100, false) // a hold, so the closed lease is not finished at once
	off.Store(true)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 0 {
		t.Fatalf("a lease of a workspace off was renewed: %v", rounds)
	}
	if _, held := f.owner.Lease("lease-1"); !held {
		t.Fatal("let go within its cutoff")
	}
	off.Store(false)
	if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrClosing) {
		t.Fatalf("a lease seen off admits once the switch is on again, before any renewal: %v", err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 || !slices.Equal(rounds[0], []string{"lease-1"}) {
		t.Fatalf("the lease once on again: %v", rounds)
	}
	off.Store(true)
	f.clock.advance(10 * time.Minute)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("a lease of a workspace off was renewed past its cutoff: %v", rounds)
	}
	if _, held := f.owner.Lease("lease-1"); held {
		t.Fatal("a lease of a workspace off, past its cutoff, is still held")
	}
}

// TestARetiredOwnerLetsALeaseGoOnceEveryHoldHasHadItsTime: a retired owner
// renews a lease whose hold, of a request that does not stream, has no
// terminal, until a hold's life and the grace have passed since it retired;
// then it renews it no more, and past its cutoff lets it go, for the
// auditor to finish. Retired again, the time counts from the first.
func TestARetiredOwnerLetsALeaseGoOnceEveryHoldHasHadItsTime(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Grace = time.Minute })
	ctx := context.Background()
	f.admit(t, 100, false) // a hold whose terminal never comes
	f.owner.Retire()
	f.clock.advance(time.Hour + time.Minute - time.Second) // a second short of its life and the grace
	sp.mu.Lock()
	sp.expiry = f.clock.Now().Add(10 * time.Minute) // what the renewal is answered
	sp.mu.Unlock()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 || !slices.Equal(rounds[0], []string{"lease-1"}) {
		t.Fatalf("the lease within its hold's life and the grace: %v", rounds)
	}
	f.clock.advance(time.Second)
	f.owner.Retire() // again: the time counts from the first
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("the lease once every hold has had its time: %v", rounds)
	}
	if _, held := f.owner.Lease("lease-1"); !held {
		t.Fatal("let go within its cutoff")
	}
	f.clock.advance(10 * time.Minute) // past the cutoff of the last renewal
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("the lease past its cutoff: %v", rounds)
	}
	if _, held := f.owner.Lease("lease-1"); held {
		t.Fatal("a retired owner's lease, every hold past its time and past its cutoff, is still held")
	}
}

// TestALeaseWhosePublishesRecoverIsRenewed: the window counts from when the
// lease's publishes began failing, and only while they do.
func TestALeaseWhosePublishesRecoverIsRenewed(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	ctx := context.Background()
	a := f.admit(t, 100, false)
	f.log.fail("lease-1", 1)
	if _, err := f.lease.Settle(ctx, a, 10, sum("a")); err != nil {
		t.Fatalf("a settle republished after one failure: %v", err)
	}
	f.clock.advance(31 * time.Second)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 || !slices.Equal(rounds[0], []string{"lease-1"}) {
		t.Fatalf("a lease whose publishes recovered is not renewed: %v", rounds)
	}
}

// TestAShortfallOutlivesTheLease: the shortfall writer retries until its
// write lands, though the lease meanwhile finished, was marked draining and
// let go (§4.2).
func TestAShortfallOutlivesTheLease(t *testing.T) {
	f, sp := spannerFixture(t, 100, nil)
	ctx := context.Background()
	a := f.admit(t, 100, false)
	sp.mu.Lock()
	sp.gate = make(chan struct{})
	sp.mu.Unlock()
	if _, err := f.lease.Settle(ctx, a, 150, sum("a")); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the write", func() bool {
		_, writes, _, _ := sp.state()
		return len(writes) == 1
	})
	f.lease.Close()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the lease let go", func() bool {
		_, held := f.owner.Lease("lease-1")
		return !held
	})
	// The held write fails after the lease is let go; the writer retries it.
	sp.mu.Lock()
	sp.failWrites = 1
	close(sp.gate)
	sp.gate = nil
	sp.mu.Unlock()
	waitFor(t, "the total stored", func() bool {
		_, _, landed, _ := sp.state()
		return slices.Equal(landed, []int64{50})
	})
	if _, writes, _, _ := sp.state(); !slices.Equal(writes, []int64{50, 50}) {
		t.Fatalf("the writes: %v", writes)
	}
}

// TestLettingAnAbandonedLeaseGoIsOneStep: a renewal's answer before the
// check keeps the lease, and one after it changes nothing.
func TestLettingAnAbandonedLeaseGoIsOneStep(t *testing.T) {
	f, _ := spannerFixture(t, 100, nil)
	f.lease.mu.Lock()
	f.lease.failedAt = start // its publishes failing since: past the window a minute on
	f.lease.mu.Unlock()
	f.clock.advance(time.Minute)
	f.lease.Renewed(start.Add(time.Hour))
	if f.lease.letIfAbandoned(f.clock.Now(), false) {
		t.Fatal("a lease a renewal's answer moved past the cutoff is let go")
	}
	f.clock.advance(time.Hour)
	if !f.lease.letIfAbandoned(f.clock.Now(), false) {
		t.Fatal("a lease no longer renewed and past its cutoff is kept")
	}
	f.lease.Renewed(start.Add(5 * time.Hour))
	f.lease.mu.Lock()
	expiry := f.lease.expiry
	f.lease.mu.Unlock()
	if !expiry.Equal(start.Add(time.Hour)) {
		t.Fatalf("a renewal's answer after the lease was let go moved its expiry to %v", expiry)
	}
}

// TestLetWaitsForTheFinish: the draining write is one of the lease's
// workers, so Let returns only once it has, though cancelled it takes 150 ms.
func TestLetWaitsForTheFinish(t *testing.T) {
	f, sp := spannerFixture(t, 100, nil)
	sp.mu.Lock()
	sp.drainGate, sp.afterCancel, sp.drainReturned = make(chan struct{}), 150*time.Millisecond, make(chan struct{})
	sp.mu.Unlock()
	f.lease.Close()
	if err := f.owner.Renew(context.Background()); err != nil {
		t.Fatal(err)
	}
	time.Sleep(20 * time.Millisecond) // the final checkpoint acknowledged, the draining write held
	f.owner.Let("lease-1")
	select {
	case <-sp.drainReturned:
	default:
		t.Fatal("Let returned before the draining write did")
	}
}

// TestTheFinalCheckpointIsTheLast: a renewal while the final checkpoint's
// acknowledgement is held publishes nothing more.
func TestTheFinalCheckpointIsTheLast(t *testing.T) {
	f, _ := spannerFixture(t, 100, nil)
	ctx := context.Background()
	f.lease.Close()
	f.log.hold()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if recs := f.log.records(t, "lease-1"); len(recs) != 1 || !recs[0].Checkpoint.Final {
		t.Fatalf("the records after the final checkpoint: %+v", recs)
	}
	f.log.letGo()
}

// TestARefusedBatchDropsEveryLeaseAtOnce: a lease whose finish is slow to
// end does not keep another refused in the same batch in use meanwhile.
func TestARefusedBatchDropsEveryLeaseAtOnce(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	ctx := context.Background()
	other, err := f.owner.Take("lease-2", "ws-1", 1000, start.Add(time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	// lease-1 finishes: its draining write is held, and once cancelled is
	// held again until the test lets it return.
	sp.mu.Lock()
	sp.drainGate, sp.drainHold = make(chan struct{}), make(chan struct{})
	sp.mu.Unlock()
	f.lease.Close()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	time.Sleep(20 * time.Millisecond) // the final checkpoint acknowledged, the draining write held
	sp.mu.Lock()
	sp.refuse["lease-1"], sp.refuse["lease-2"] = true, true
	sp.mu.Unlock()
	renewed := make(chan error, 1)
	go func() { renewed <- f.owner.Renew(ctx) }()
	waitFor(t, "lease-2 dropped", func() bool {
		_, held := f.owner.Lease("lease-2")
		return !held
	})
	if _, err := other.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrPastCutoff) {
		t.Fatalf("an admission under a lease dropped beside a slow one: %v", err)
	}
	select {
	case <-renewed:
		t.Fatal("the round returned while lease-1's finish is held")
	default:
	}
	close(sp.drainHold)
	if err := <-renewed; err != nil {
		t.Fatal(err)
	}
}

// TestAbandonmentAndARenewalRace: run together, either the renewal's answer
// keeps the lease, or the lease is let go and the answer changes nothing;
// never both.
func TestAbandonmentAndARenewalRace(t *testing.T) {
	for range 300 {
		f, _ := spannerFixture(t, 100, nil)
		f.lease.mu.Lock()
		f.lease.failedAt = start
		f.lease.mu.Unlock()
		f.clock.advance(time.Minute) // past the window and the cutoff
		now := f.clock.Now()
		later := start.Add(time.Hour)
		var abandoned bool
		var wg sync.WaitGroup
		wg.Add(2)
		go func() {
			defer wg.Done()
			abandoned = f.lease.letIfAbandoned(now, false)
		}()
		go func() {
			defer wg.Done()
			f.lease.Renewed(later)
		}()
		wg.Wait()
		f.lease.mu.Lock()
		extended := f.lease.expiry.Equal(later)
		f.lease.mu.Unlock()
		if abandoned == extended {
			t.Fatalf("let go %v, and the renewal's answer taken %v", abandoned, extended)
		}
		f.owner.Stop()
	}
}

// TestAMarkedWorkspacesLeaseClosesOnRenew: a round after a workspace is marked
// asks once for the distinct non-closing workspaces, closes every lease of the
// marked workspace before its checkpoint so the checkpoint returns free room,
// refuses the next admission for room, keeps serving and renewing open holds
// until they settle, never reopens the lease, and leaves another workspace's
// lease untouched.
func TestAMarkedWorkspacesLeaseClosesOnRenew(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	ctx := context.Background()
	key1 := ShardKey{Workspace: "ws-1", Region: "us-central1", Shard: 0}
	key2 := ShardKey{Workspace: "ws-2", Region: "us-central1", Shard: 0}

	// Attach lease-1 to key1, add a second lease for ws-1 and one for ws-2.
	f.owner.mu.Lock()
	sh1 := f.owner.shardLocked(key1)
	f.lease.shard = sh1
	sh1.leases = append(sh1.leases, f.lease)
	sh2 := f.owner.shardLocked(key2)
	f.owner.mu.Unlock()
	lease1b, err := f.owner.take("lease-1b", "ws-1", 500, start.Add(time.Minute), sh1)
	if err != nil {
		t.Fatal(err)
	}
	lease2, err := f.owner.take("lease-2", "ws-2", 1000, start.Add(time.Minute), sh2)
	if err != nil {
		t.Fatal(err)
	}

	hold1, err := f.owner.Admit(key1, Admission{Estimate: 200, Boot: boot})
	if err != nil || hold1.Lease != "lease-1" {
		t.Fatalf("initial ws-1 admit: %+v %v", hold1, err)
	}
	if _, err := f.owner.Admit(key2, Admission{Estimate: 100, Boot: boot}); err != nil {
		t.Fatalf("initial ws-2 admit: %v", err)
	}

	sp.mu.Lock()
	sp.debt["ws-1"] = true
	sp.mu.Unlock()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}

	calls := sp.debtReadCalls()
	if len(calls) != 1 || !slices.Equal(calls[0], []string{"ws-1", "ws-2"}) {
		t.Fatalf("debt calls after round 1 = %v, want [[ws-1 ws-2]]", calls)
	}
	if _, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrNoRoom) {
		t.Fatalf("ws-1 admit after debt close: %v, want ErrNoRoom", err)
	}
	if _, err := f.lease.Admit(Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrClosing) {
		t.Fatalf("lease-1 admit after debt close: %v, want ErrClosing", err)
	}
	r1 := f.lastRecord(t)
	if r1.Kind != record.Checkpoint || r1.Checkpoint == nil || r1.Checkpoint.Return != 800 || r1.Checkpoint.Final ||
		r1.Checkpoint.Open != 1 || r1.Checkpoint.OpenSum != 200 {
		t.Fatalf("lease-1 round 1 checkpoint = %+v %+v, want Return=800 Final=false Open=1 OpenSum=200", r1, r1.Checkpoint)
	}
	// lease-1b had no open holds, so its round 1 checkpoint is final and ends it.
	r1b := f.log.records(t, "lease-1b")
	if len(r1b) != 1 || r1b[0].Checkpoint == nil || r1b[0].Checkpoint.Return != 500 || !r1b[0].Checkpoint.Final {
		t.Fatalf("lease-1b round 1 records = %+v, want final checkpoint returning 500", r1b)
	}
	select {
	case <-lease1b.stopped:
	case <-time.After(time.Minute):
		t.Fatal("lease-1b did not stop after its final checkpoint")
	}
	// ws-2's lease is untouched.
	r2 := f.log.records(t, "lease-2")
	if len(r2) != 1 || r2[0].Checkpoint == nil || r2[0].Checkpoint.Return != 0 || r2[0].Checkpoint.Final {
		t.Fatalf("lease-2 round 1 records = %+v, want non-closing checkpoint", r2)
	}
	if got, err := f.owner.Admit(key2, Admission{Estimate: 50, Boot: boot}); err != nil || got.Lease != lease2.id {
		t.Fatalf("ws-2 admit after ws-1 marked: %+v %v", got, err)
	}

	// Clearing the mark does not reopen lease-1, and round 2 does not query ws-1
	// again while its only lease is already closing, yet still renews lease-1.
	sp.mu.Lock()
	sp.debt["ws-1"] = false
	sp.mu.Unlock()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	calls = sp.debtReadCalls()
	if len(calls) != 2 || !slices.Equal(calls[1], []string{"ws-2"}) {
		t.Fatalf("debt calls after round 2 = %v, want second call [ws-2]", calls)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 2 || !slices.Contains(rounds[1], "lease-1") {
		t.Fatalf("round 2 renewals = %v, want lease-1 still renewed", rounds)
	}
	if _, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrNoRoom) {
		t.Fatalf("ws-1 admit after mark cleared: %v, want ErrNoRoom", err)
	}

	// lease-1's open hold settles and the next round finishes the lease.
	if _, err := f.lease.Settle(ctx, hold1.Auth, 150, sum("hold1")); err != nil {
		t.Fatalf("settling open hold on closed lease: %v", err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	last := f.lastRecord(t)
	if last.Kind != record.Checkpoint || last.Checkpoint == nil || last.Checkpoint.Consumed != 150 ||
		last.Checkpoint.Return != 50 || !last.Checkpoint.Final {
		t.Fatalf("lease-1 final checkpoint = %+v %+v, want Consumed=150 Return=50 Final=true", last, last.Checkpoint)
	}
	select {
	case <-f.lease.stopped:
	case <-time.After(time.Minute):
		t.Fatal("lease-1 did not stop after its final checkpoint")
	}
	if _, held := f.owner.Lease("lease-1"); held {
		t.Fatal("lease-1 is still held after finishing")
	}
}

// TestAFailedDebtReadKeepsRenewingAndClosesNextRound: when InDebt fails, the
// round logs the error once, closes nothing, still renews its leases, and the
// next round's read closes the marked workspace's lease.
func TestAFailedDebtReadKeepsRenewingAndClosesNextRound(t *testing.T) {
	logged := &lines{}
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Logf = logged.logf })
	ctx := context.Background()
	key1 := ShardKey{Workspace: "ws-1", Region: "us-central1", Shard: 0}
	f.owner.mu.Lock()
	sh1 := f.owner.shardLocked(key1)
	f.lease.shard = sh1
	sh1.leases = append(sh1.leases, f.lease)
	f.owner.mu.Unlock()

	if _, err := f.owner.Admit(key1, Admission{Estimate: 200, Boot: boot}); err != nil {
		t.Fatal(err)
	}
	sp.mu.Lock()
	sp.debt["ws-1"] = true
	sp.failDebt = 1
	sp.mu.Unlock()

	if err := f.owner.Renew(ctx); err != nil {
		t.Fatalf("round 1 with failed debt read returned %v, want nil", err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 || !slices.Equal(rounds[0], []string{"lease-1"}) {
		t.Fatalf("round 1 renewals = %v, want [[lease-1]]", rounds)
	}
	f.lease.mu.Lock()
	expiry := f.lease.expiry
	f.lease.mu.Unlock()
	if !expiry.Equal(sp.expiry) {
		t.Fatalf("lease expiry = %v, want %v", expiry, sp.expiry)
	}
	logs := logged.all()
	if len(logs) != 1 || !strings.Contains(logs[0], "debt read failed") {
		t.Fatalf("logs after failed debt read = %q, want one error line", logs)
	}
	if r := f.lastRecord(t); r.Checkpoint == nil || r.Checkpoint.Return != 0 || r.Checkpoint.Final {
		t.Fatalf("round 1 checkpoint after failed debt read = %+v, want non-closing", r)
	}
	if _, err := f.owner.Admit(key1, Admission{Estimate: 100, Boot: boot}); err != nil {
		t.Fatalf("admission after failed debt read: %v, want success", err)
	}

	// Next round asks again, closes the lease, and returns the remaining 700.
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if got := logged.all(); len(got) != 1 {
		t.Fatalf("logs after clean round 2 = %q, want no new log", got)
	}
	if calls := sp.debtReadCalls(); len(calls) != 2 {
		t.Fatalf("debt calls = %v, want 2", calls)
	}
	if _, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrNoRoom) {
		t.Fatalf("admission after round 2 debt close: %v, want ErrNoRoom", err)
	}
	if r := f.lastRecord(t); r.Checkpoint == nil || r.Checkpoint.Return != 700 || r.Checkpoint.Final {
		t.Fatalf("round 2 checkpoint = %+v, want Return=700 Final=false", r)
	}
}

// TestAnOwnerWithNoLeasesDoesNotReadDebt: an owner holding no leases, or only
// leases already closing, makes no InDebt call.
func TestAnOwnerWithNoLeasesDoesNotReadDebt(t *testing.T) {
	sp := newFakeSpanner()
	sp.expiry = start.Add(10 * time.Minute)
	c := &clock{now: start}
	o, err := New(Config{
		Epoch: 1, Node: "owner-1", Spanner: sp, RenewEvery: time.Hour, Window: 30 * time.Second, KeyStatus: 7,
		Skew: 2 * time.Second, AnswerWait: time.Second, HoldLife: time.Hour, HeartbeatEvery: 30 * time.Second,
		Clock: c.Now, Enabled: everyWorkspace, NewAuthorization: store.NewAuthorizationID,
	}, newFakeLog())
	if err != nil {
		t.Fatal(err)
	}
	defer o.Stop()
	ctx := context.Background()

	if err := o.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if calls := sp.debtReadCalls(); len(calls) != 0 {
		t.Fatalf("owner with no leases made debt calls: %v", calls)
	}

	l, err := o.Take(store.NewLeaseID(), "ws-1", 1000, start.Add(time.Minute))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := l.Admit(Admission{Estimate: 100, Boot: boot}); err != nil {
		t.Fatal(err)
	}
	l.Close()
	if err := o.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if calls := sp.debtReadCalls(); len(calls) != 0 {
		t.Fatalf("owner with only closing leases made debt calls: %v", calls)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("closing lease renewals = %v, want 1", rounds)
	}
}

// TestDebtReadDoesNotBlockRenewalsOrRequests: renewals finish before the debt
// read begins, admissions run while the debt read is in flight, and cancelling
// the round's context cancels the debt read.
func TestDebtReadDoesNotBlockRenewalsOrRequests(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Logf = func(string, ...any) {} })
	sp.mu.Lock()
	sp.debtReading = make(chan struct{}, 1)
	sp.debtGate = make(chan struct{})
	sp.mu.Unlock()

	done := make(chan error, 1)
	go func() { done <- f.owner.Renew(context.Background()) }()
	select {
	case <-sp.debtReading:
	case <-time.After(time.Minute):
		t.Fatal("debt read did not begin")
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("renewals before debt read returned = %v, want 1", rounds)
	}
	if _, err := f.lease.Admit(Admission{Estimate: 10, Boot: boot}); err != nil {
		t.Fatalf("admission while debt read is in flight: %v", err)
	}
	close(sp.debtGate)
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(time.Minute):
		t.Fatal("round did not finish")
	}

	// Cancelling the round's context ends the debt read.
	sp.mu.Lock()
	sp.debtGate = nil
	sp.debtWaitCancel = true
	sp.mu.Unlock()
	rctx, rcancel := context.WithCancel(context.Background())
	go func() { done <- f.owner.Renew(rctx) }()
	select {
	case <-sp.debtReading:
	case <-time.After(time.Minute):
		t.Fatal("second debt read did not begin")
	}
	rcancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("round with cancelled debt read returned %v, want nil", err)
		}
	case <-time.After(time.Minute):
		t.Fatal("round did not return after context cancellation")
	}
}
