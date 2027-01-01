package owner

import (
	"context"
	"errors"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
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
	// debt marks workspaces in debt. debtCalls has each question's workspaces,
	// failDebt fails that many of them, and with debtAnswer set an answer, once
	// read, waits for it. One whose context ended meanwhile waits for debtReturn,
	// when set, and with debtLate has its answer all the same. failRenewals fails
	// every renewal.
	debt         map[string]bool
	debtCalls    [][]string
	failDebt     int
	debtAnswer   chan struct{}
	debtReturn   chan struct{}
	debtLate     bool
	failRenewals bool
	// onRenew, when set, runs as a renewal arrives, before its answer.
	onRenew func()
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
	if f.onRenew != nil {
		f.onRenew()
	}
	if f.failRenewals {
		return nil, time.Time{}, errors.New("unavailable")
	}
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
	f.debtCalls = append(f.debtCalls, slices.Clone(workspaces))
	fails, answer := f.failDebt > 0, f.debtAnswer
	if fails {
		f.failDebt--
	}
	out := make(map[string]bool, len(workspaces))
	for _, ws := range workspaces {
		out[ws] = f.debt[ws]
	}
	f.mu.Unlock()
	if fails {
		return nil, errors.New("debt read failed")
	}
	if answer != nil {
		select {
		case <-answer:
		case <-ctx.Done():
			if f.debtReturn != nil {
				<-f.debtReturn
			}
			if f.debtLate {
				return out, nil
			}
			return nil, ctx.Err()
		}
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

// TestRunRenewsEveryRenewEvery: the owner's loop renews once in each
// RenewEvery, not later, so a lease has several renewals in its window.
func TestRunRenewsEveryRenewEvery(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		const every = 5 * time.Second
		f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.RenewEvery = every })
		ctx, cancel := context.WithCancel(t.Context())
		done := make(chan struct{})
		go func() { defer close(done); f.owner.Run(ctx) }()
		synctest.Wait()
		renewals := func() int { rounds, _, _, _ := sp.state(); return len(rounds) }
		for n := range 4 {
			time.Sleep(every - time.Nanosecond)
			synctest.Wait()
			if got := renewals(); got != n {
				t.Fatalf("%d renewals just before %v, want %d", got, time.Duration(n+1)*every, n)
			}
			time.Sleep(time.Nanosecond)
			synctest.Wait()
			if got := renewals(); got != n+1 {
				t.Fatalf("%d renewals after %v, want %d", got, time.Duration(n+1)*every, n+1)
			}
		}
		cancel()
		<-done
	})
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
// once (LeaseLifecycle's OwnerDrops) while its workspace is on: it holds it no
// more, publishes nothing for it, renews it no more, and answers a terminal
// under it past_cutoff and a heartbeat retry.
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

// TestAWorkspaceOffsLeaseServesItsStreamToTheEnd: once the switch no longer
// enables the lease's workspace, the lease admits nothing more, even with the
// workspace on again, and the owner renews it round after round, so a stream
// open under it beats and settles long after the expiry that the lease had
// then. With its last hold decided the lease ends by its final checkpoint.
func TestAWorkspaceOffsLeaseServesItsStreamToTheEnd(t *testing.T) {
	var off atomic.Bool
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Enabled = func(string) bool { return !off.Load() } })
	ctx := context.Background()
	s := f.admit(t, 100, true)
	had := f.lease.expiry
	off.Store(true)
	refused := func(when string) {
		t.Helper()
		off.Store(false)
		if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrClosing) {
			t.Fatalf("%s: a lease seen off admits once the switch is on again: %v", when, err)
		}
		off.Store(true)
	}
	for n := int64(1); n <= 5; n++ {
		sp.mu.Lock()
		sp.expiry = f.clock.Now().Add(time.Minute)
		sp.mu.Unlock()
		if err := f.owner.Renew(ctx); err != nil {
			t.Fatal(err)
		}
		if rounds, _, _, _ := sp.state(); len(rounds) != int(n) || !slices.Equal(rounds[n-1], []string{"lease-1"}) {
			t.Fatalf("round %d of a lease whose workspace is off: %v", n, rounds)
		}
		if r := f.log.records(t, "lease-1")[0]; n == 1 && (r.Checkpoint == nil || r.Checkpoint.Return != 900) {
			t.Fatalf("the first round's record, which returns the free room: %+v", r)
		}
		checkpoints := 0
		for _, r := range f.log.records(t, "lease-1") {
			if r.Checkpoint != nil {
				checkpoints++
			}
		}
		if want := int(n) + 1; checkpoints != want { // one each round, and one before the first renewal
			t.Fatalf("round %d: %d checkpoints, want %d", n, checkpoints, want)
		}
		refused("round " + strconv.FormatInt(n, 10))
		f.clock.advance(25 * time.Second)
		if _, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: n, Hash: sum("h" + strconv.FormatInt(n, 10)), Usage: n,
			Running: n, Basis: []byte("terms"), EchoGranted: n > 1}); err != nil {
			t.Fatalf("heartbeat %d of a stream whose workspace is off: %v", n, err)
		}
	}
	if !f.clock.Now().After(had) {
		t.Fatalf("the stream did not outlive the lease's expiry of then, %v", had)
	}
	off.Store(false)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 6 || !slices.Equal(rounds[5], []string{"lease-1"}) {
		t.Fatalf("a round with the workspace on again: %v", rounds)
	}
	refused("on again for a round")
	if _, err := f.lease.Settle(ctx, s, 50, sum("s")); err != nil {
		t.Fatalf("the settle of a stream whose workspace is off: %v", err)
	}
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the lease's end", func() bool { _, held := f.owner.Lease("lease-1"); return !held })
	if r := f.lastRecord(t); r.Checkpoint == nil || !r.Checkpoint.Final || r.Checkpoint.Consumed != 50 {
		t.Fatalf("the lease's last record: %+v", r)
	}
	if _, _, _, drained := sp.state(); !slices.Equal(drained, []string{"lease-1"}) {
		t.Fatalf("leases marked draining: %v", drained)
	}
}

// TestAWorkspaceOffsRevokedLeaseServesToItsCutoff: a stop revokes the
// workspace's leases with its switch, so a lease whose workspace is off is
// refused its renewal. It is not let go at once: it serves its holds until the
// cutoff that it has, no renewal is asked for it again, with the workspace on
// again either, and past the cutoff it is let go.
func TestAWorkspaceOffsRevokedLeaseServesToItsCutoff(t *testing.T) {
	var off atomic.Bool
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Enabled = func(string) bool { return !off.Load() } })
	ctx := context.Background()
	a, s := f.admit(t, 100, false), f.admit(t, 100, true)
	off.Store(true)
	sp.mu.Lock()
	sp.refuse["lease-1"] = true
	sp.mu.Unlock()
	cutoff := f.lease.expiry.Add(-f.owner.cfg.Skew) // the one it has before it is refused
	round := func(when string, held bool) {
		t.Helper()
		if err := f.owner.Renew(ctx); err != nil {
			t.Fatal(err)
		}
		if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
			t.Fatalf("%s: renewals asked for a lease refused one: %v", when, rounds)
		}
		if _, got := f.owner.Lease("lease-1"); got != held {
			t.Fatalf("%s: held %v, want %v", when, got, held)
		}
	}
	round("refused", true)
	if _, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 1, Running: 1,
		Basis: []byte("terms")}); err != nil {
		t.Fatalf("a heartbeat before the cutoff: %v", err)
	}
	if _, err := f.lease.Settle(ctx, a, 10, sum("a")); err != nil {
		t.Fatalf("a settle before the cutoff: %v", err)
	}
	round("still off", true)
	off.Store(false)
	round("on again", true)
	if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrClosing) {
		t.Fatalf("a revoked lease admits once the switch is on again: %v", err)
	}
	f.clock.advance(cutoff.Sub(f.clock.Now()) - time.Nanosecond)
	round("just before its cutoff", true)
	f.clock.advance(time.Nanosecond)
	round("at its cutoff", false)
	if _, err := f.lease.Heartbeat(ctx, s, HeartbeatOf{GatewaySeq: 2, Hash: sum("h2"), Usage: 2, Running: 2,
		EchoGranted: true}); !errors.Is(err, ErrRetry) {
		t.Fatalf("a heartbeat past the cutoff: %v", err)
	}
}

// TestAWorkspaceOffsFreeRoomIsReturnedBeforeTheRenewal: a stop turns the switch
// off and revokes the lease, and Spanner refuses the renewal only past the
// cutoff, when nothing more can be published. What the lease had free has been
// returned before, all but its hold's 100. A lease without a hold ends by its
// final checkpoint, and the round asks for no renewal, though the checkpoint is
// not acknowledged yet.
func TestAWorkspaceOffsFreeRoomIsReturnedBeforeTheRenewal(t *testing.T) {
	for _, held := range []int64{0, 100} {
		var off atomic.Bool
		f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Enabled = func(string) bool { return !off.Load() } })
		if held > 0 {
			f.admit(t, held, false)
		}
		off.Store(true)
		sp.mu.Lock()
		sp.refuse["lease-1"] = true
		sp.onRenew = func() { f.clock.advance(time.Hour) }
		sp.mu.Unlock()
		if held == 0 {
			f.log.hold()
		}
		if err := f.owner.Renew(context.Background()); err != nil {
			t.Fatal(err)
		}
		if held == 0 {
			f.log.letGo()
		}
		records := f.log.records(t, "lease-1")
		if len(records) != 1 || records[0].Checkpoint == nil || records[0].Checkpoint.Return != 1000-held ||
			records[0].Checkpoint.Final != (held == 0) {
			t.Fatalf("holding %d: the records %+v", held, records)
		}
		waitFor(t, "the lease's end", func() bool { _, has := f.owner.Lease("lease-1"); return !has })
		rounds, _, _, drained := sp.state()
		if held == 0 && (len(rounds) != 0 || !slices.Equal(drained, []string{"lease-1"})) {
			t.Fatalf("without a hold: renewals %v, marked draining %v", rounds, drained)
		}
		if held > 0 && (len(rounds) != 1 || len(drained) != 0) {
			t.Fatalf("with a hold: renewals %v, marked draining %v", rounds, drained)
		}
	}
}

// TestALeaseFoundOffIsNotRenewedOnceItsFinalCheckpointIsStored: a lease found
// off is renewed while its final checkpoint is not acknowledged, since past the
// cutoff that record could not be published again. Once it is, the rounds leave
// the lease out while the owner's write that marks it draining does not land,
// with the workspace on again too, and past its cutoff it is let go, which
// leaves it to the auditor to mark.
func TestALeaseFoundOffIsNotRenewedOnceItsFinalCheckpointIsStored(t *testing.T) {
	var off atomic.Bool
	renew := func(t *testing.T, f *fixture) {
		t.Helper()
		if err := f.owner.Renew(context.Background()); err != nil {
			t.Fatal(err)
		}
	}
	// Each ends with the final checkpoint handed over, its acknowledgement
	// held, and the workspace off, after as many renewals as it says.
	for _, c := range []struct {
		name     string
		renewals int
		until    func(t *testing.T, f *fixture)
	}{
		{"without a hold", 0, func(t *testing.T, f *fixture) {
			f.log.hold()
			off.Store(true)
			renew(t, f)
		}},
		{"its hold settled", 2, func(t *testing.T, f *fixture) {
			auth := f.admit(t, 100, false)
			off.Store(true)
			renew(t, f)
			if _, err := f.lease.Settle(context.Background(), auth, 20, sum("s")); err != nil {
				t.Fatal(err)
			}
			f.log.hold()
			renew(t, f)
		}},
		{"closed before its workspace went off", 1, func(t *testing.T, f *fixture) {
			f.log.hold()
			f.lease.Close()
			renew(t, f)
			off.Store(true)
		}},
	} {
		t.Run(c.name, func(t *testing.T) {
			off.Store(false)
			f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Enabled = func(string) bool { return !off.Load() } })
			sp.mu.Lock()
			sp.expiry = f.clock.Now().Add(time.Minute)
			sp.drainGate, sp.drainBegun = make(chan struct{}), make(chan struct{}, 1)
			sp.mu.Unlock()
			renewals := func(when string, want int) {
				t.Helper()
				if rounds, _, _, _ := sp.state(); len(rounds) != want {
					t.Fatalf("%s: %d renewals, want %d", when, len(rounds), want)
				}
			}
			c.until(t, f)
			renewals("the final checkpoint handed over", c.renewals)
			renew(t, f)
			renewals("a round before its acknowledgement", c.renewals+1)
			f.log.letGo()
			waitFor(t, "the draining write's begin", func() bool {
				select {
				case <-sp.drainBegun:
					return true
				default:
					return false
				}
			})
			renew(t, f)
			renewals("a round after its acknowledgement", c.renewals+1)
			off.Store(false)
			renew(t, f)
			renewals("the workspace on again", c.renewals+1)
			if _, held := f.owner.Lease("lease-1"); !held {
				t.Fatal("the lease was let go before its cutoff")
			}
			f.clock.advance(time.Minute)
			renew(t, f)
			renewals("past the cutoff", c.renewals+1)
			if _, held := f.owner.Lease("lease-1"); held {
				t.Fatal("the lease is held past its cutoff")
			}
			if _, _, _, drained := sp.state(); len(drained) != 0 {
				t.Fatalf("marked draining by the owner: %v", drained)
			}
		})
	}
}

// TestEachRefusedLeaseGoesByItsOwnWorkspace: of two leases refused in one
// round, that of a workspace that is off serves on to its cutoff, and that of
// one that is on is dropped.
func TestEachRefusedLeaseGoesByItsOwnWorkspace(t *testing.T) {
	for _, off := range []string{"ws-1", "ws-2"} {
		var gone atomic.Bool
		f, sp := spannerFixture(t, 1000, nil, func(c *Config) {
			c.Enabled = func(ws string) bool { return ws != off || !gone.Load() }
		})
		other, err := f.owner.Take("lease-2", "ws-2", 1000, start.Add(time.Minute))
		if err != nil {
			t.Fatal(err)
		}
		// A hold under each: closed, a lease without one ends by itself.
		f.admit(t, 100, false)
		if _, err := other.Admit(Admission{Estimate: 100, Boot: boot}); err != nil {
			t.Fatal(err)
		}
		gone.Store(true)
		sp.mu.Lock()
		sp.refuse["lease-1"], sp.refuse["lease-2"] = true, true
		sp.mu.Unlock()
		if err := f.owner.Renew(context.Background()); err != nil {
			t.Fatal(err)
		}
		rounds, _, _, _ := sp.state()
		if len(rounds) != 1 || !slices.Equal(slices.Sorted(slices.Values(rounds[0])), []string{"lease-1", "lease-2"}) {
			t.Fatalf("%s off: refused %v", off, rounds)
		}
		_, first := f.owner.Lease("lease-1")
		_, second := f.owner.Lease("lease-2")
		if first != (off == "ws-1") || second != (off == "ws-2") {
			t.Fatalf("%s off: lease-1 held %v, lease-2 held %v", off, first, second)
		}
	}
}

// TestAStopDuringARenewalClosesTheLease: a stop that turns the switch off and
// revokes the lease while a renewal is on its way, after the round looked at
// the switch, closes the lease as well: on again before the next round, the
// workspace is admitted nothing more under it, and its hold is still served. The
// free room is returned by that round's checkpoint, and the next round, which
// finds the workspace off, publishes one checkpoint like any.
func TestAStopDuringARenewalClosesTheLease(t *testing.T) {
	var off atomic.Bool
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Enabled = func(string) bool { return !off.Load() } })
	ctx := context.Background()
	a := f.admit(t, 100, false)
	sp.mu.Lock()
	sp.refuse["lease-1"] = true
	sp.onRenew = func() { off.Store(true) }
	sp.mu.Unlock()
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	if rounds, _, _, _ := sp.state(); len(rounds) != 1 {
		t.Fatalf("renewals asked for: %v", rounds)
	}
	off.Store(false)
	if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrClosing) {
		t.Fatalf("a lease revoked during its renewal admits: %v", err)
	}
	off.Store(true)
	if err := f.owner.Renew(ctx); err != nil {
		t.Fatal(err)
	}
	var returned []int64
	for _, r := range f.log.records(t, "lease-1") {
		returned = append(returned, r.Checkpoint.Return)
	}
	if !slices.Equal(returned, []int64{900, 0}) {
		t.Fatalf("what the two rounds' checkpoints return: %v", returned)
	}
	if _, err := f.lease.Settle(ctx, a, 10, sum("a")); err != nil {
		t.Fatalf("a settle before the cutoff: %v", err)
	}
}

// TestAWorkspaceOffsLeaseIsRenewedNoLongerThanAHoldLives: a hold that never
// ends, its terminal lost and its release undecided, keeps the lease of a
// workspace that is off no longer than a hold's life and the grace from when it
// was found off, not from when the lease was taken, on again meanwhile or not;
// or from when its owner retired, if that was before. Then the lease takes no
// renewal and is let go past its cutoff, for the auditor to finish.
func TestAWorkspaceOffsLeaseIsRenewedNoLongerThanAHoldLives(t *testing.T) {
	for _, c := range []struct{ again, retired bool }{{false, false}, {true, false}, {false, true}} {
		var off atomic.Bool
		f, sp := spannerFixture(t, 1000, nil, func(c *Config) {
			c.Enabled, c.Grace = func(string) bool { return !off.Load() }, time.Minute
		})
		round := func(when string, renewals int, held bool) {
			t.Helper()
			sp.mu.Lock()
			sp.expiry = f.clock.Now().Add(time.Minute)
			sp.mu.Unlock()
			if err := f.owner.Renew(context.Background()); err != nil {
				t.Fatal(err)
			}
			rounds, _, _, _ := sp.state()
			if _, got := f.owner.Lease("lease-1"); len(rounds) != renewals || got != held {
				t.Fatalf("%+v, %s: %d renewals, held %v; want %d, %v", c, when, len(rounds), got, renewals, held)
			}
		}
		f.clock.advance(20 * time.Minute)
		round("taken a while ago", 1, true)
		f.admit(t, 100, false)
		f.clock.advance(5 * time.Minute)
		from := f.clock.Now() // what the time counts from
		if c.retired {
			f.owner.Retire()
			f.clock.advance(5 * time.Minute)
		}
		off.Store(true)
		round("found off", 2, true)
		off.Store(!c.again)
		after := func(d time.Duration) { f.clock.advance(from.Add(d).Sub(f.clock.Now())) }
		after(30 * time.Minute)
		round("half a hold's life on", 3, true)
		after(time.Hour + time.Minute - time.Nanosecond)
		round("just before a hold's life and the grace", 4, true)
		after(time.Hour + time.Minute)
		round("a hold's life and the grace on", 4, true)
		f.clock.advance(f.lease.expiry.Add(-f.owner.cfg.Skew).Sub(f.clock.Now()))
		round("at its cutoff", 4, false)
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

// TestARefusedBatchDropsEveryLeaseAtOnce: of leases whose workspace is on, one
// whose finish is slow to end does not keep another refused in the same batch
// in use meanwhile.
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

// inShards puts the fixture's lease into its shard, so that a request finds it
// through the owner, and adds a lease of ws-2 in a shard of its own.
func inShards(t *testing.T, f *fixture) (key1, key2 ShardKey) {
	t.Helper()
	key1 = ShardKey{Workspace: "ws-1", Region: "us-central1", Shard: 0}
	key2 = ShardKey{Workspace: "ws-2", Region: "us-central1", Shard: 0}
	f.owner.mu.Lock()
	sh1, sh2 := f.owner.shardLocked(key1), f.owner.shardLocked(key2)
	f.lease.shard = sh1
	sh1.leases = append(sh1.leases, f.lease)
	f.owner.mu.Unlock()
	if _, err := f.owner.take("lease-2", "ws-2", 1000, start.Add(time.Minute), sh2); err != nil {
		t.Fatal(err)
	}
	return key1, key2
}

func (f *fakeSpanner) mark(workspace string, inDebt bool) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.debt[workspace] = inDebt
}

// TestTheLeasesOfAWorkspaceInDebtClose: one question for the workspaces of the
// open leases, each once. Every lease of the marked one closes: it admits
// nothing, returns its free room at the next round, serves its open hold until
// that ends, and does not open again when the mark is gone. The other
// workspace's lease goes on.
func TestTheLeasesOfAWorkspaceInDebtClose(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := spannerFixture(t, 1000, nil)
		ctx := context.Background()
		key1, key2 := inShards(t, f)
		lease1b, err := f.owner.take("lease-1b", "ws-1", 500, start.Add(time.Minute), f.lease.shard)
		if err != nil {
			t.Fatal(err)
		}
		hold, err := f.owner.Admit(key1, Admission{Estimate: 200, Boot: boot})
		if err != nil || hold.Lease != "lease-1" {
			t.Fatalf("the first request: %+v %v", hold, err)
		}
		round := func() {
			t.Helper()
			f.owner.CloseInDebt(ctx)
			if err := f.owner.Renew(ctx); err != nil {
				t.Fatal(err)
			}
		}

		sp.mark("ws-1", true)
		round()
		if calls := sp.debtReadCalls(); len(calls) != 1 || !slices.Equal(calls[0], []string{"ws-1", "ws-2"}) {
			t.Fatalf("the questions: %v, want one for ws-1 and ws-2", calls)
		}
		if _, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrNoRoom) {
			t.Fatalf("a request of a workspace in debt: %v, want ErrNoRoom", err)
		}
		if r := f.lastRecord(t); r.Checkpoint == nil || r.Checkpoint.Return != 800 || r.Checkpoint.Final ||
			r.Checkpoint.Open != 1 || r.Checkpoint.OpenSum != 200 {
			t.Fatalf("lease-1's checkpoint: %+v, want 800 returned and the hold of 200 open", r.Checkpoint)
		}
		// lease-1b has no hold open, so its checkpoint is its last.
		if r := f.log.records(t, "lease-1b"); len(r) != 1 || r[0].Checkpoint == nil || r[0].Checkpoint.Return != 500 ||
			!r[0].Checkpoint.Final {
			t.Fatalf("lease-1b's records: %+v, want a final checkpoint that returns 500", r)
		}
		<-lease1b.stopped
		if r := f.log.records(t, "lease-2"); len(r) != 1 || r[0].Checkpoint == nil || r[0].Checkpoint.Return != 0 ||
			r[0].Checkpoint.Final {
			t.Fatalf("lease-2's records: %+v, want a checkpoint that returns nothing", r)
		}
		if got, err := f.owner.Admit(key2, Admission{Estimate: 50, Boot: boot}); err != nil || got.Lease != "lease-2" {
			t.Fatalf("a request of the other workspace: %+v %v", got, err)
		}

		sp.mark("ws-1", false)
		round()
		if calls := sp.debtReadCalls(); len(calls) != 2 || !slices.Equal(calls[1], []string{"ws-2"}) {
			t.Fatalf("the questions: %v, want the second for ws-2 alone", calls)
		}
		if rounds, _, _, _ := sp.state(); len(rounds) != 2 || !slices.Contains(rounds[1], "lease-1") {
			t.Fatalf("the renewals: %v, want lease-1, whose hold is open, still renewed", rounds)
		}
		if _, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrNoRoom) {
			t.Fatalf("a request once the mark is gone: %v, want ErrNoRoom of the closed lease", err)
		}

		if _, err := f.lease.Settle(ctx, hold.Auth, 150, sum("hold")); err != nil {
			t.Fatalf("settling the hold of a closed lease: %v", err)
		}
		round()
		if r := f.lastRecord(t); r.Checkpoint == nil || r.Checkpoint.Consumed != 150 || r.Checkpoint.Return != 50 ||
			!r.Checkpoint.Final {
			t.Fatalf("lease-1's last checkpoint: %+v, want 150 consumed, 50 returned, final", r.Checkpoint)
		}
		<-f.lease.stopped
	})
}

// TestAFailedDebtQuestionClosesNothing: it is logged once, and the next one
// closes the lease.
func TestAFailedDebtQuestionClosesNothing(t *testing.T) {
	logged := &lines{}
	f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Logf = logged.logf })
	ctx := context.Background()
	key1, _ := inShards(t, f)
	sp.mark("ws-1", true)
	sp.failDebt = 1

	f.owner.CloseInDebt(ctx)
	if logs := logged.all(); len(logs) != 1 || !strings.Contains(logs[0], "debt read failed") {
		t.Fatalf("the log after a failed question: %q, want one line", logs)
	}
	if _, err := f.owner.Admit(key1, Admission{Estimate: 100, Boot: boot}); err != nil {
		t.Fatalf("a request after a failed question: %v", err)
	}
	f.owner.CloseInDebt(ctx)
	if _, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrNoRoom) {
		t.Fatalf("a request after the next question: %v, want ErrNoRoom", err)
	}
	if logs := logged.all(); len(logs) != 1 {
		t.Fatalf("the log after an answer: %q, want no new line", logs)
	}
}

// TestAnOwnerWithNoOpenLeaseAsksForNoDebt: with no lease, with one that is
// closing already, and once it has stopped.
func TestAnOwnerWithNoOpenLeaseAsksForNoDebt(t *testing.T) {
	f, sp := spannerFixture(t, 1000, nil)
	ctx := context.Background()
	f.admit(t, 100, false) // keeps the lease, which is closing below
	f.lease.Close()
	f.owner.CloseInDebt(ctx)
	f.owner.Let("lease-1")
	f.owner.CloseInDebt(ctx)
	f.owner.Stop()
	f.owner.CloseInDebt(ctx)
	if calls := sp.debtReadCalls(); len(calls) != 0 {
		t.Fatalf("the questions: %v, want none", calls)
	}
}

// asksWithoutALock fails when a question about debt holds a lock while it waits
// for its answer. A test that leaves a question open begins with it: with a lock
// held it would stand at that mutex until the bubble's minute is over.
func asksWithoutALock(t *testing.T) {
	t.Helper()
	f, sp := spannerFixture(t, 1000, nil)
	synctest.Wait() // the fixture's own workers are at rest
	sp.debtAnswer = make(chan struct{})
	asked := make(chan struct{})
	go func() {
		defer close(asked)
		f.owner.CloseInDebt(context.Background())
	}()
	synctest.Wait()
	calls, held := len(sp.debtReadCalls()), []string{}
	for name, mu := range map[string]*sync.Mutex{
		"the owner's": &f.owner.mu, "the lease's": &f.lease.mu, "the renewals'": &f.owner.round, "the reaper's": &f.owner.reaping,
	} {
		if !mu.TryLock() {
			held = append(held, name)
			continue
		}
		mu.Unlock()
	}
	close(sp.debtAnswer)
	<-asked
	if calls != 1 || len(held) != 0 {
		t.Fatalf("%d questions under way, want one, and it holds %v lock, want none", calls, held)
	}
}

// TestADebtAnswerIsNotAboutALeaseThatCameMeanwhile: the mark was read, then
// cleared, and a new lease granted, before the answer came. The lease that the
// question was about closes and the new one admits.
func TestADebtAnswerIsNotAboutALeaseThatCameMeanwhile(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		asksWithoutALock(t)
		f, sp := spannerFixture(t, 1000, nil)
		key1, _ := inShards(t, f)
		sp.mark("ws-1", true)
		answer := make(chan struct{})
		sp.debtAnswer = answer
		asked := make(chan struct{})
		go func() {
			defer close(asked)
			f.owner.CloseInDebt(context.Background())
		}()
		synctest.Wait() // the marks are read, and the answer is under way
		sp.mark("ws-1", false)
		if _, err := f.owner.take("lease-1b", "ws-1", 500, start.Add(time.Minute), f.lease.shard); err != nil {
			t.Fatal(err)
		}
		close(answer)
		<-asked
		if _, err := f.lease.Admit(Admission{Estimate: 10, Boot: boot}); !errors.Is(err, ErrClosing) {
			t.Fatalf("the lease that was asked about: %v, want ErrClosing", err)
		}
		if got, err := f.owner.Admit(key1, Admission{Estimate: 10, Boot: boot}); err != nil || got.Lease != "lease-1b" {
			t.Fatalf("a request on the lease that came meanwhile: %+v %v", got, err)
		}
	})
}

// TestALateDebtAnswerClosesNothing: a question has the time to the next one.
// Its answer after that, or none, is logged once and closes nothing, though
// Spanner's client may still give one.
func TestALateDebtAnswerClosesNothing(t *testing.T) {
	for _, late := range []bool{true, false} {
		bubble.Test(t, func(t *testing.T) {
			asksWithoutALock(t)
			logged := &lines{}
			f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.RenewEvery, c.Logf = 7*time.Second, logged.logf })
			key1, _ := inShards(t, f)
			sp.mark("ws-1", true)
			sp.debtAnswer, sp.debtLate = make(chan struct{}), late
			began := time.Now()
			f.owner.CloseInDebt(context.Background())
			if took := time.Since(began); took != 7*time.Second {
				t.Fatalf("a question without an answer took %v, want the seven seconds to the next", took)
			}
			if _, err := f.owner.Admit(key1, Admission{Estimate: 1, Boot: boot}); err != nil {
				t.Fatalf("a request after an answer that came late (%v): %v", late, err)
			}
			if logs := logged.all(); len(logs) != 1 || !strings.Contains(logs[0], "deadline exceeded") {
				t.Fatalf("the log: %q, want one line of the deadline", logs)
			}
		})
	}
}

// overdue is a context whose time is over and that does not say so yet, as one
// is while its timer's callback waits to run.
type overdue struct{ context.Context }

func (overdue) Deadline() (time.Time, bool) { return time.Now(), true }

// TestADebtAnswerIsLateByTheClock: an answer that comes when its time is over
// closes nothing, also before its context has heard of it.
func TestADebtAnswerIsLateByTheClock(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		logged := &lines{}
		f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Logf = logged.logf })
		sp.mark("ws-1", true)
		f.owner.CloseInDebt(overdue{context.Background()})
		if calls := sp.debtReadCalls(); len(calls) != 1 {
			t.Fatalf("the questions: %v, want one", calls)
		}
		if _, err := f.lease.Admit(Admission{Estimate: 1, Boot: boot}); err != nil {
			t.Fatalf("a request after an answer that came late: %v", err)
		}
		if logs := logged.all(); len(logs) != 1 || !strings.Contains(logs[0], "deadline exceeded") {
			t.Fatalf("the log: %q, want one line of the deadline", logs)
		}
	})
}

// running starts Run at a round every five seconds, and gives what lets one
// round's time go by: the owner's clock moves with the bubble's, and Spanner
// gives a renewal thirty seconds from it.
func running(t *testing.T, f *fixture, sp *fakeSpanner) (round func()) {
	t.Helper()
	ran := make(chan struct{})
	ctx, cancel := context.WithCancel(context.Background())
	go func() {
		defer close(ran)
		f.owner.Run(ctx)
	}()
	t.Cleanup(func() {
		cancel()
		<-ran
	})
	synctest.Wait()
	return func() {
		f.clock.advance(5 * time.Second)
		sp.mu.Lock()
		sp.expiry = f.clock.Now().Add(30 * time.Second)
		sp.mu.Unlock()
		time.Sleep(5 * time.Second)
		synctest.Wait()
	}
}

func everyFiveSeconds(c *Config) {
	c.RenewEvery = 5 * time.Second
	c.Logf = func(string, ...any) {}
}

// TestTheDebtQuestionsGoByTheRenewalsTime: one as each such time is over.
func TestTheDebtQuestionsGoByTheRenewalsTime(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := spannerFixture(t, 1000, nil, everyFiveSeconds, func(c *Config) { c.RenewEvery = 7 * time.Second })
		ctx, cancel := context.WithCancel(context.Background())
		ran := make(chan struct{})
		go func() {
			defer close(ran)
			f.owner.Run(ctx)
		}()
		defer func() {
			cancel()
			<-ran
		}()
		synctest.Wait()
		for i := range 3 {
			time.Sleep(7*time.Second - 1)
			synctest.Wait()
			if calls := sp.debtReadCalls(); len(calls) != i {
				t.Fatalf("%d questions just before round %d, want %d", len(calls), i+1, i)
			}
			time.Sleep(1)
			synctest.Wait()
			if calls := sp.debtReadCalls(); len(calls) != i+1 {
				t.Fatalf("%d questions at round %d, want %d", len(calls), i+1, i+1)
			}
		}
	})
}

// TestNothingWaitsForADebtAnswer: while no question is answered the leases are
// renewed and admit long past the expiry they came with, and the first answer
// closes the lease. A question that its deadline ends gives way to the next;
// one that goes on after its deadline (stuck) holds up the questions alone.
func TestNothingWaitsForADebtAnswer(t *testing.T) {
	for _, stuck := range []bool{false, true} {
		bubble.Test(t, func(t *testing.T) {
			asksWithoutALock(t)
			f, sp := spannerFixture(t, 1000, nil, everyFiveSeconds)
			key1, key2 := inShards(t, f)
			sp.mark("ws-1", true)
			sp.debtAnswer = make(chan struct{})
			questions, end := 20, func() {}
			if stuck {
				questions, end = 1, stick(sp)
			}
			round := running(t, f, sp)
			t.Cleanup(end)
			for i := range 20 { // 100 seconds: the leases came with 60
				round()
				for _, key := range []ShardKey{key1, key2} {
					if _, err := f.owner.Admit(key, Admission{Estimate: 1, Boot: boot}); err != nil {
						t.Fatalf("%s's request at round %d, with no answer about debt: %v", key.Workspace, i+1, err)
					}
				}
			}
			if rounds, _, _, _ := sp.state(); len(rounds) != 20 {
				t.Fatalf("%d rounds of renewals, want 20", len(rounds))
			}
			if calls := sp.debtReadCalls(); len(calls) != questions {
				t.Fatalf("%d questions about debt, want %d", len(calls), questions)
			}
			sp.mu.Lock()
			reads := len(sp.cursors)
			sp.mu.Unlock()
			if reads != 40 {
				t.Fatalf("%d reads of the two leases' drain logs, want 40", reads)
			}
			checkpoints := 0
			for _, r := range f.log.records(t, "lease-1") {
				if r.Checkpoint != nil {
					checkpoints++
				}
			}
			if checkpoints != 20 {
				t.Fatalf("%d checkpoints of lease-1, want 20", checkpoints)
			}
			sp.mu.Lock()
			sp.debtAnswer = nil
			sp.mu.Unlock()
			end()
			round()
			if _, err := f.owner.Admit(key1, Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrNoRoom) {
				t.Fatalf("a request once a question is answered: %v, want ErrNoRoom", err)
			}
		})
	}
}

// stick makes a question that its context ended go on until end is called.
func stick(sp *fakeSpanner) (end func()) {
	sp.debtReturn = make(chan struct{})
	return sync.OnceFunc(func() { close(sp.debtReturn) })
}

// TestTheReaperWaitsForNoDebtAnswer: each pass reaps what is due by then,
// beside a question that never ends.
func TestTheReaperWaitsForNoDebtAnswer(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		asksWithoutALock(t)
		f, sp, _ := adoptFixture(t, everyFiveSeconds)
		var holds []string
		var due []time.Time
		for range 2 {
			a := f.admit(t, 100, true)
			deadline, err := f.lease.Heartbeat(context.Background(), a, HeartbeatOf{GatewaySeq: 1, Hash: sum("h1"), Usage: 10,
				Running: 20, Basis: []byte("terms")})
			if err != nil {
				t.Fatal(err)
			}
			holds, due = append(holds, a), append(due, deadline.Add(time.Minute))
			f.clock.advance(5 * time.Second)
		}
		f.clock.advance(due[0].Sub(f.clock.Now()) - time.Second) // one is due in each of the next two rounds
		renew(t, f)
		sp.debtAnswer = make(chan struct{})
		end := stick(sp)
		round := running(t, f, sp)
		t.Cleanup(end)
		for i, hold := range holds {
			round()
			if r := lastTerminal(t, f); r.Kind != record.Reap || r.Auth != hold {
				t.Fatalf("the reaper's pass %d: %+v, want hold %s reaped", i+1, r, hold)
			}
		}
		if calls := sp.debtReadCalls(); len(calls) != 1 {
			t.Fatalf("the questions: %v, want one under way", calls)
		}
	})
}

// TestRunEndsWithItsDebtQuestion: Run returns once the question that its
// context ended has.
func TestRunEndsWithItsDebtQuestion(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		asksWithoutALock(t)
		f, sp := spannerFixture(t, 1000, nil, everyFiveSeconds)
		sp.debtAnswer = make(chan struct{})
		end := stick(sp)
		defer end()
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		ran := make(chan struct{})
		go func() {
			defer close(ran)
			f.owner.Run(ctx)
		}()
		synctest.Wait()
		time.Sleep(5 * time.Second)
		synctest.Wait()
		if calls := sp.debtReadCalls(); len(calls) != 1 {
			t.Fatalf("the questions: %v, want one under way", calls)
		}
		began := time.Now()
		cancel()
		synctest.Wait()
		select {
		case <-ran:
			t.Fatal("Run returned with its question still under way")
		default:
		}
		end()
		<-ran
		if took := time.Since(began); took != 0 {
			t.Fatalf("Run took %v to end, want its question ended with its context", took)
		}
	})
}

// TestDebtClosesALeaseWhoseRenewalsFail: the question does not depend on a
// renewal, which may fail for as long as the lease has left.
func TestDebtClosesALeaseWhoseRenewalsFail(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		f, sp := spannerFixture(t, 1000, nil, everyFiveSeconds)
		key1, _ := inShards(t, f)
		sp.failRenewals = true
		round := running(t, f, sp)
		round()
		if _, err := f.owner.Admit(key1, Admission{Estimate: 1, Boot: boot}); err != nil {
			t.Fatalf("a request before the mark: %v", err)
		}
		sp.mark("ws-1", true)
		round()
		if _, err := f.owner.Admit(key1, Admission{Estimate: 1, Boot: boot}); !errors.Is(err, ErrNoRoom) {
			t.Fatalf("a request after the mark, the renewals failing: %v, want ErrNoRoom", err)
		}
	})
}

// TestStoppingEndsADebtQuestion: Stop ends the question and returns once it
// has ended, and nothing is logged of it.
func TestStoppingEndsADebtQuestion(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		asksWithoutALock(t)
		logged := &lines{}
		f, sp := spannerFixture(t, 1000, nil, func(c *Config) { c.Logf = logged.logf })
		sp.debtAnswer = make(chan struct{})
		end := stick(sp)
		defer end()
		asked := make(chan struct{})
		go func() {
			defer close(asked)
			f.owner.CloseInDebt(context.Background())
		}()
		synctest.Wait()
		if calls := sp.debtReadCalls(); len(calls) != 1 {
			t.Fatalf("the questions: %v, want one under way", calls)
		}
		began := time.Now()
		stopped := make(chan struct{})
		go func() {
			defer close(stopped)
			f.owner.Stop()
		}()
		synctest.Wait()
		select {
		case <-stopped:
			t.Fatal("Stop returned with the question still under way")
		default:
		}
		end()
		<-stopped
		<-asked
		if took := time.Since(began); took != 0 {
			t.Fatalf("Stop took %v, want the question ended at once", took)
		}
		if logs := logged.all(); len(logs) != 0 {
			t.Fatalf("the log: %q, want nothing of a question that Stop ended", logs)
		}
	})
}
