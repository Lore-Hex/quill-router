package auditor

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"cloud.google.com/go/spanner"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/Lore-Hex/quill-router/fastpath/internal/bubble"
	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
)

// lines keeps what a part logs.
type lines struct {
	mu  sync.Mutex
	got []string
}

func (l *lines) logf(format string, args ...any) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.got = append(l.got, fmt.Sprintf(format, args...))
}

func (l *lines) with(s string) []string {
	l.mu.Lock()
	defer l.mu.Unlock()
	var out []string
	for _, line := range l.got {
		if strings.Contains(line, s) {
			out = append(out, line)
		}
	}
	return out
}

// guard is a real time that no passing test comes near.
const guard = 2 * time.Minute

// atOnce is what ch gives in a bubble with no time passing. A plain receive
// would let the bubble's clock run on to whatever made ch wait.
func atOnce[T any](t *testing.T, what string, ch <-chan T) T {
	t.Helper()
	synctest.Wait()
	select {
	case v := <-ch:
		return v
	default:
	}
	t.Fatalf("%s: not at once", what)
	panic("unreachable")
}

// noTime is for a bubble: f returns with no time gone by. Unlike atOnce, it
// does for a goroutine that still waits for a mutex, which a bubble never
// takes for idle.
func noTime(t *testing.T, what string, f func()) {
	t.Helper()
	began := time.Now()
	f()
	if took := time.Since(began); took != 0 {
		t.Fatalf("%s took %v, want no time", what, took)
	}
}

// bubbled is f in a bubble, for a subtest.
func bubbled(f func(*testing.T)) func(*testing.T) {
	return func(t *testing.T) { bubble.Test(t, f) }
}

// instant is f in a bubble, for a subtest, and requires that it takes no
// time from its start to its end: a step that waits, however briefly, fails.
func instant(f func(*testing.T)) func(*testing.T) {
	return bubbled(func(t *testing.T) {
		t.Helper()
		noTime(t, t.Name(), func() { f(t) })
	})
}

// within runs f, and fails the test if it hangs.
func within(t *testing.T, what string, f func()) {
	t.Helper()
	done := make(chan struct{})
	go func() {
		defer close(done)
		f()
	}()
	select {
	case <-done:
	case <-time.After(guard):
		t.Fatalf("%s did not return", what)
	}
}

// blocking is every store the auditor's parts call, each call held until
// its context ends, as a Spanner call held on the client's side was on
// 2026-10-26; calls counts them by name.
type blocking struct {
	mu    sync.Mutex
	calls map[string]int
}

func (b *blocking) block(ctx context.Context, name string) error {
	b.mu.Lock()
	if b.calls == nil {
		b.calls = map[string]int{}
	}
	b.calls[name]++
	b.mu.Unlock()
	<-ctx.Done()
	return ctx.Err()
}

func (b *blocking) count(name string) int {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.calls[name]
}

func (b *blocking) FindLease(ctx context.Context, _ string) (store.LeaseRef, error) {
	return store.LeaseRef{}, b.block(ctx, "FindLease")
}
func (b *blocking) Load(ctx context.Context, _ store.LeaseRef) (store.Loaded, error) {
	return store.Loaded{}, b.block(ctx, "Load")
}
func (b *blocking) ReadLease(ctx context.Context, _ store.LeaseRef) (store.Lease, time.Time, error) {
	return store.Lease{}, time.Time{}, b.block(ctx, "ReadLease")
}
func (b *blocking) LoadWinners(ctx context.Context, _ store.LeaseRef) ([]store.Pack, time.Time, error) {
	return nil, time.Time{}, b.block(ctx, "LoadWinners")
}
func (b *blocking) Commit(ctx context.Context, _ []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	return nil, time.Time{}, b.block(ctx, "Commit")
}
func (b *blocking) StopForGap(ctx context.Context, _ store.LeaseRef, _, _ int64) (bool, time.Time, error) {
	return false, time.Time{}, b.block(ctx, "StopForGap")
}
func (b *blocking) ReadDrainSince(ctx context.Context, _ store.LeaseRef, _ time.Time) ([]store.DrainRow, time.Time, error) {
	return nil, time.Time{}, b.block(ctx, "ReadDrainSince")
}
func (b *blocking) Reap(ctx context.Context, _ store.LeaseRef, _ int64, _ time.Time, _ store.ReapRow) (store.Refusal, time.Time, error) {
	return "", time.Time{}, b.block(ctx, "Reap")
}
func (b *blocking) CloseLease(ctx context.Context, _ store.LeaseRef, _ int64, _, _ time.Time) (store.CloseResult, error) {
	return store.CloseResult{}, b.block(ctx, "CloseLease")
}
func (b *blocking) ScanUnretired(ctx context.Context, _ store.LeaseRef, _ int) ([]store.LeaseRef, error) {
	return nil, b.block(ctx, "ScanUnretired")
}
func (b *blocking) RetireLease(ctx context.Context, _ store.LeaseRef) (store.RetireResult, error) {
	return store.RetireResult{}, b.block(ctx, "RetireLease")
}
func (b *blocking) ScanExpired(ctx context.Context, _ time.Time, _ int) ([]store.Expired, time.Time, error) {
	return nil, time.Time{}, b.block(ctx, "ScanExpired")
}
func (b *blocking) AuditorMarkDraining(ctx context.Context, _ store.LeaseRef, _ time.Time) (bool, time.Time, error) {
	return false, time.Time{}, b.block(ctx, "AuditorMarkDraining")
}
func (b *blocking) ScanDraining(ctx context.Context, _ string, _ store.LeaseRef, _ int) ([]store.LeaseRef, error) {
	return nil, b.block(ctx, "ScanDraining")
}
func (b *blocking) PendingPacks(ctx context.Context, _ store.PendingPack, _ int) ([]store.PendingPack, error) {
	return nil, b.block(ctx, "PendingPacks")
}
func (b *blocking) ReadStagedBatch(ctx context.Context, _ ...store.StagedKey) ([]store.StagedRecord, error) {
	return nil, b.block(ctx, "ReadStagedBatch")
}
func (b *blocking) ReadStagedUpTo(ctx context.Context, _ int, _ ...store.StagedKey) ([]store.StagedRecord, bool, error) {
	return nil, false, b.block(ctx, "ReadStagedUpTo")
}
func (b *blocking) ReadSettleAuthorizations(ctx context.Context, _ []string) (map[string]store.CompareAuthRow, error) {
	return nil, b.block(ctx, "ReadSettleAuthorizations")
}
func (b *blocking) ReadSettleReservations(ctx context.Context, _ []string) (map[string]store.CompareReservationRow, error) {
	return nil, b.block(ctx, "ReadSettleReservations")
}
func (b *blocking) ReadSettleGenerations(ctx context.Context, _ []string) (map[string]store.CompareGenerationRow, error) {
	return nil, b.block(ctx, "ReadSettleGenerations")
}
func (b *blocking) ReadKeyUsageShards(ctx context.Context, _ []string) (map[string]int64, error) {
	return nil, b.block(ctx, "ReadKeyUsageShards")
}
func (b *blocking) ReadQuarantined(ctx context.Context, _ []string) (map[string]string, error) {
	return nil, b.block(ctx, "ReadQuarantined")
}
func (b *blocking) WriteSettles(ctx context.Context, _ []store.WonSettle) (store.SettleWrites, error) {
	return store.SettleWrites{}, b.block(ctx, "WriteSettles")
}
func (b *blocking) WriteRecords(ctx context.Context, _ []store.LeaseRecord) error {
	return b.block(ctx, "WriteRecords")
}
func (b *blocking) MarkPackDone(ctx context.Context, _ store.LeaseRef, _ int64) (bool, error) {
	return false, b.block(ctx, "MarkPackDone")
}
func (b *blocking) DropStaged(ctx context.Context, _ ...store.StagedKey) error {
	return b.block(ctx, "DropStaged")
}
func (b *blocking) RetiredStaged(ctx context.Context, _ int) ([]store.StagedKey, error) {
	return nil, b.block(ctx, "RetiredStaged")
}
func (b *blocking) QuarantineUnstaged(ctx context.Context, _ store.LeaseRef, _ int64, _ []store.UnstagedWinner) ([]string, error) {
	return nil, b.block(ctx, "QuarantineUnstaged")
}
func (b *blocking) ReadQuarantine(ctx context.Context, _ string, _ int) ([]store.QuarantineEntry, error) {
	return nil, b.block(ctx, "ReadQuarantine")
}
func (b *blocking) ClearMissing(ctx context.Context, _ []string) error {
	return b.block(ctx, "ClearMissing")
}
func (b *blocking) Retired(ctx context.Context, _ []store.LeaseRef) (map[store.LeaseRef]bool, error) {
	return nil, b.block(ctx, "Retired")
}
func (b *blocking) StageRecords(ctx context.Context, _ []store.StagedRecord) ([]error, error) {
	return nil, b.block(ctx, "StageRecords")
}

// TestEveryStoreCallHasADeadline: each Spanner call of the runtime, the
// ticker, the pending work and the stager returns once its deadline has
// run out, though the call itself would wait for ever, with the deadline's
// error, and the failure is logged by its class alone.
func TestEveryStoreCallHasADeadline(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		const d = 20 * time.Millisecond
		b, l := &blocking{}, &lines{}
		bd := bound{d: d, j: newJournal(l.logf)}
		rs, ts := boundStore{s: b, bound: bd}, boundTickStore{s: b, bound: bd}
		ps, ss := boundPendingStore{s: b, bound: bd}, boundStagingStore{s: b, bound: bd}
		ws := boundSettleRowStore{s: b, bound: bd}
		ref := store.LeaseRef{Workspace: "ws-secret", LeaseID: "lease-1"}
		ctx := context.Background()
		calls := map[string]func() error{
			"runtime FindLease":      func() error { _, err := rs.FindLease(ctx, "lease-1"); return err },
			"runtime Load":           func() error { _, err := rs.Load(ctx, ref); return err },
			"runtime ReadLease":      func() error { _, _, err := rs.ReadLease(ctx, ref); return err },
			"runtime LoadWinners":    func() error { _, _, err := rs.LoadWinners(ctx, ref); return err },
			"runtime Commit":         func() error { _, _, err := rs.Commit(ctx, nil); return err },
			"runtime StopForGap":     func() error { _, _, err := rs.StopForGap(ctx, ref, 1, 2); return err },
			"runtime ReadDrainSince": func() error { _, _, err := rs.ReadDrainSince(ctx, ref, time.Time{}); return err },
			"runtime Reap": func() error {
				_, _, err := rs.Reap(ctx, ref, 1, time.Time{}, store.ReapRow{})
				return err
			},
			"runtime CloseLease": func() error {
				_, err := rs.CloseLease(ctx, ref, 1, time.Time{}, time.Time{})
				return err
			},
			"runtime ScanUnretired":      func() error { _, err := rs.ScanUnretired(ctx, store.LeaseRef{}, 1); return err },
			"runtime RetireLease":        func() error { _, err := rs.RetireLease(ctx, ref); return err },
			"ticker ScanExpired":         func() error { _, _, err := ts.ScanExpired(ctx, time.Time{}, 1); return err },
			"ticker AuditorMarkDraining": func() error { _, _, err := ts.AuditorMarkDraining(ctx, ref, time.Time{}); return err },
			"ticker ScanDraining":        func() error { _, err := ts.ScanDraining(ctx, "r", ref, 1); return err },
			"pending PendingPacks":       func() error { _, err := ps.PendingPacks(ctx, store.PendingPack{}, 1); return err },
			"pending LoadWinners":        func() error { _, _, err := ps.LoadWinners(ctx, ref); return err },
			"pending ReadStagedBatch":    func() error { _, err := ps.ReadStagedBatch(ctx); return err },
			"pending ReadStagedUpTo":     func() error { _, _, err := ps.ReadStagedUpTo(ctx, 1); return err },
			"pending WriteRecords":       func() error { return ps.WriteRecords(ctx, nil) },
			"pending MarkPackDone":       func() error { _, err := ps.MarkPackDone(ctx, ref, 1); return err },
			"pending DropStaged":         func() error { return ps.DropStaged(ctx) },
			"pending RetiredStaged":      func() error { _, err := ps.RetiredStaged(ctx, 1); return err },
			"pending QuarantineUnstaged": func() error { _, err := ps.QuarantineUnstaged(ctx, ref, 1, nil); return err },
			"pending ReadQuarantine":     func() error { _, err := ps.ReadQuarantine(ctx, "", 1); return err },
			"pending ClearMissing":       func() error { return ps.ClearMissing(ctx, nil) },
			"pending Retired":            func() error { _, err := ps.Retired(ctx, nil); return err },
			"settle authorizations":      func() error { _, err := ws.ReadSettleAuthorizations(ctx, nil); return err },
			"settle reservations":        func() error { _, err := ws.ReadSettleReservations(ctx, nil); return err },
			"settle generations":         func() error { _, err := ws.ReadSettleGenerations(ctx, nil); return err },
			"settle key shards":          func() error { _, err := ws.ReadKeyUsageShards(ctx, nil); return err },
			"settle quarantined":         func() error { _, err := ws.ReadQuarantined(ctx, nil); return err },
			"settle WriteSettles":        func() error { _, err := ws.WriteSettles(ctx, nil); return err },
			"stager FindLease":           func() error { _, err := ss.FindLease(ctx, "lease-1"); return err },
			"stager StageRecords": func() error {
				_, err := ss.StageRecords(ctx, []store.StagedRecord{{Ref: ref}})
				return err
			},
		}
		// Every method of every store interface is called.
		if n := 11 + 3 + 12 + 6 + 2; len(calls) != n {
			t.Fatalf("%d calls, of %d", len(calls), n)
		}
		for name, call := range calls {
			began := time.Now()
			err := call()
			if took := time.Since(began); !errors.Is(err, context.DeadlineExceeded) || took != d {
				t.Fatalf("%s: %v after %v, want its deadline after %v", name, err, took, d)
			}
		}
		for _, line := range l.with("auditor: spanner") {
			if !strings.HasSuffix(line, "failed: DeadlineExceeded") || strings.Contains(line, "ws-secret") {
				t.Fatalf("the line %q", line)
			}
		}
		if got := l.with("spanner commit failed"); len(got) != 1 {
			t.Fatalf("the commit's lines: %q", got)
		}
	})
}

// TestTheStagerHasADeadline: the stager's store is under StoreDeadline.
func TestTheStagerHasADeadline(t *testing.T) {
	s, err := NewStager(&blocking{}, func(string, string) {})
	if err != nil {
		t.Fatal(err)
	}
	if b, ok := s.store.(boundStagingStore); !ok || b.d != StoreDeadline {
		t.Fatalf("the stager's store is %#v", s.store)
	}
}

// TestFailuresAreLoggedAtMostEveryPeriod: the first failure of a kind is
// logged at once, the rest withheld and counted until the period has
// passed; a failure's text, which can name a workspace, never is, nor a
// failure that is the caller's own ending, nor an answer the callers act
// on.
func TestFailuresAreLoggedAtMostEveryPeriod(t *testing.T) {
	l := &lines{}
	b := bound{d: time.Second, j: newJournal(l.logf)}
	ctx := context.Background()
	unavailable := status.Error(codes.Unavailable, "session for workspace ws-secret")
	for range 3 {
		b.failed(ctx, "load", "lease-1", unavailable)
	}
	b.failed(ctx, "commit", "", errors.New("store: lease {ws-secret lease-1} twice in one commit"))
	b.failed(ctx, "load", "lease-1", store.ErrNoLease)
	b.failed(ctx, "stage record", "lease-1", fmt.Errorf("%w: ws-secret", store.ErrRetired))
	ended, cancel := context.WithCancel(ctx)
	cancel()
	b.failed(ended, "scan draining", "", context.Canceled)
	want := []string{"auditor: spanner load of lease lease-1 failed: Unavailable", "auditor: spanner commit failed: other"}
	if !slices.Equal(l.got, want) {
		t.Fatalf("logged %q", l.got)
	}
	// Once the period has passed, the next line says how many were
	// withheld.
	b.j.mu.Lock()
	b.j.last["spanner load"] = time.Now().Add(-logEvery)
	b.j.mu.Unlock()
	b.failed(ctx, "load", "lease-2", unavailable)
	if got := l.got[len(l.got)-1]; got != "auditor: spanner load of lease lease-2 failed: Unavailable (and 2 more in the last 30s)" {
		t.Fatalf("logged %q", got)
	}
}

// hanging is the fixture's store, its every call under relaxed: a deadline
// that a test shortens does not bound the emulator's own calls.
type hanging struct{ *flaky }

// setupBound bounds each of the emulator's calls the tests make through
// hanging, in place of the runtime's deadline.
const setupBound = 30 * time.Second

// relaxed is ctx without its deadline, bounded by setupBound instead, and
// ended still when ctx is cancelled.
func relaxed(ctx context.Context) (context.Context, context.CancelFunc) {
	r, cancel := context.WithTimeout(context.WithoutCancel(ctx), setupBound)
	stop := context.AfterFunc(ctx, func() {
		if errors.Is(ctx.Err(), context.Canceled) {
			cancel()
		}
	})
	return r, func() { stop(); cancel() }
}

func (h *hanging) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.Commit(ctx, reqs)
}

func (h *hanging) FindLease(ctx context.Context, id string) (store.LeaseRef, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.FindLease(ctx, id)
}

func (h *hanging) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.Load(ctx, ref)
}

func (h *hanging) ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.ReadLease(ctx, ref)
}

func (h *hanging) LoadWinners(ctx context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.LoadWinners(ctx, ref)
}

func (h *hanging) StopForGap(ctx context.Context, ref store.LeaseRef, version, seq int64) (bool, time.Time, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.StopForGap(ctx, ref, version, seq)
}

func (h *hanging) ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.ReadDrainSince(ctx, ref, cursor)
}

func (h *hanging) Reap(ctx context.Context, ref store.LeaseRef, version int64, tick time.Time,
	r store.ReapRow) (store.Refusal, time.Time, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.Reap(ctx, ref, version, tick, r)
}

func (h *hanging) CloseLease(ctx context.Context, ref store.LeaseRef, version int64, drainRead,
	now time.Time) (store.CloseResult, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.CloseLease(ctx, ref, version, drainRead, now)
}

func (h *hanging) ScanUnretired(ctx context.Context, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.ScanUnretired(ctx, after, limit)
}

func (h *hanging) RetireLease(ctx context.Context, ref store.LeaseRef) (store.RetireResult, error) {
	ctx, cancel := relaxed(ctx)
	defer cancel()
	return h.flaky.RetireLease(ctx, ref)
}

// offline is a runtime on a store in memory, with n leases of 1,000 open,
// its clock the bubble's.
func offline(t *testing.T, n int, changes ...func(*Config)) (*Runtime, *memStore, []store.LeaseRef) {
	t.Helper()
	ms, began := newMemStore(), time.Now()
	ms.now = func() time.Time { return start.Add(time.Second + time.Since(began)) }
	var refs []store.LeaseRef
	for i := range n {
		refs = append(refs, store.LeaseRef{Workspace: "ws", LeaseID: fmt.Sprintf("lease-%d", i)})
		ms.addLease(store.Lease{Ref: refs[i], State: "open", Allocation: 1000, Granted: 1000})
	}
	rt, _, _ := newOfflineRuntime(t, ms, &fakeClock{}, append([]func(*Config){func(c *Config) { c.Clock = ms.now }},
		changes...)...)
	return rt, ms, refs
}

// TestACommitThatHangsEndsAtItsDeadline: a commit held on the client's
// side returns once its deadline has run out, as one whose outcome is
// unknown: the round goes on, the lease is read again, and the next round
// commits and acknowledges its records, with nothing booked twice.
func TestACommitThatHangsEndsAtItsDeadline(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		l, began := &lines{}, time.Now()
		rt, ms, refs := offline(t, 1, func(c *Config) { c.deadline, c.logf = 100*time.Millisecond, l.logf })
		hang := true
		ms.onCommit = func(ctx context.Context, _ []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if !hang {
				return nil, time.Time{}, nil, false
			}
			hang = false
			<-ctx.Done()
			return nil, time.Time{}, ctx.Err(), true
		}
		ds := []*fakeDelivery{on(t, refs[0], settle(1, "a", 40, 0)), on(t, refs[0], settle(2, "b", 7, 0))}
		handleAll(rt, ds...)
		round(rt)
		// The hang is all that takes time, here and to the test's end.
		if took := time.Since(began); took != 100*time.Millisecond {
			t.Fatalf("a round whose commit hangs took %v, want its deadline, 100ms", took)
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0}) {
			t.Fatalf("acknowledged after a commit that ran out of time: %v", got)
		}
		if got := l.with("auditor: spanner commit failed: DeadlineExceeded"); len(got) != 1 {
			t.Fatalf("logged %q", l.got)
		}
		round(rt)
		if took := time.Since(began); took != 100*time.Millisecond {
			t.Fatalf("the next round took %v", took-100*time.Millisecond)
		}
		if got := acks(ds...); !slices.Equal(got, []int{1, 1}) {
			t.Fatalf("acknowledged after the next round: %v", got)
		}
		if n := ms.getLoadCalls(); n != 2 {
			t.Fatalf("the lease was read %d times, want once more after its commit failed", n)
		}
		if l, _, money, _ := ms.snapshot(refs[0]); l.AppliedSeq != 2 || l.CommitVersion != 1 ||
			!slices.Equal(money, []store.MoneyOp{{Book: true, Charge: 40}, {Book: true, Charge: 7}}) {
			t.Fatalf("the lease: %+v, its money %+v", l, money)
		}
	})
}

// TestASlowRoundIsLogged: a round of commits past SlowCommitRound is
// logged, with how long it took and how many commits it made.
func TestASlowRoundIsLogged(t *testing.T) {
	f := newRuntimeFixture(t)
	l := &lines{}
	rt := f.runtime(func(c *Config) { c.slowRound, c.logf = time.Nanosecond, l.logf })
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)))
	rt.round(context.Background())
	if got := l.with("auditor: a round of commits took "); len(got) != 1 || !strings.Contains(got[0], "(1 commits; slow past 1ns)") {
		t.Fatalf("logged %q", l.got)
	}
}

// TestAWedgedRoundFailsTheMember: a round of commits that never returns,
// its commit deaf to its context, fails the member once it has run past
// its limit: Run ends its context, so its source asks again for the
// records it held, and returns ErrCommitStalled without waiting for the
// round, so the process can exit and the other members take its leases.
func TestAWedgedRoundFailsTheMember(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		l, w := &lines{}, newWedged(t)
		rt, ms, refs := offline(t, 1, func(c *Config) {
			c.CommitEvery, c.stall, c.logf = 5*time.Millisecond, 300*time.Millisecond, l.logf
		})
		ms.onCommit = w.commit
		d := on(t, refs[0], settle(1, "a", 40, 0))
		src := &endingSource{d: d}
		began := time.Now()
		err := rt.Run(context.Background(), src)
		// The watchdog looks four times a limit: at 300 ms the commit, begun
		// at 5 ms, is not past it.
		if took := time.Since(began); !errors.Is(err, ErrCommitStalled) || took != 375*time.Millisecond {
			t.Fatalf("Run returned %v after %v, want 375ms", err, took)
		}
		if !src.ended.Load() || d.acked() != 0 {
			t.Fatalf("the source's context ended %v; the record acknowledged %d times", src.ended.Load(), d.acked())
		}
		if got := l.with("auditor: a spanner commit has been under way "); len(got) != 1 ||
			!strings.Contains(got[0], " under way 370ms, past 300ms") {
			t.Fatalf("logged %q", l.got)
		}
	})
}

// wedged is a commit that waits until the test ends, whatever its context.
// It closes entered as the first begins.
type wedged struct {
	until, entered chan struct{}
	enter          sync.Once
}

func newWedged(t *testing.T) *wedged {
	w := &wedged{until: make(chan struct{}), entered: make(chan struct{})}
	t.Cleanup(func() { close(w.until) })
	return w
}

func (w *wedged) commit(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
	w.enter.Do(func() { close(w.entered) })
	<-w.until
	return nil, time.Time{}, errInjected, true
}

// endingSource delivers its record, then waits for ctx, and notes that it
// ended: the subscription asks again for every record it holds then.
type endingSource struct {
	d     *fakeDelivery
	ended atomic.Bool
}

func (s *endingSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	handle(ctx, s.d)
	<-ctx.Done()
	s.ended.Store(true)
	return nil
}

// TestAnIdleRuntimeIsNotStalled: the limit is on a round under way, not on
// the time between rounds: a runtime that has no round to make runs on.
func TestAnIdleRuntimeIsNotStalled(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		rt, _, _ := offline(t, 1, func(c *Config) { c.stall = time.Second })
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- rt.Run(ctx, fakeSource{}) }()
		time.Sleep(150 * time.Minute)
		select {
		case err := <-done:
			t.Fatalf("an idle runtime returned %v", err)
		default:
		}
		cancel()
		if err := atOnce(t, "Run, its context ended", done); err != nil {
			t.Fatal(err)
		}
	})
}

// TestATickerRoundWhoseReadHangsGoesOn: the ticker's scan for expired
// leases returns at its deadline, and the round goes on to the draining
// leases, whose read returns at its own.
func TestATickerRoundWhoseReadHangsGoesOn(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		b := &blocking{}
		tk, err := NewTicker(TickerConfig{Store: b, Log: leaseLogFunc(nil), Region: "r", Every: time.Hour, Limit: 1,
			Wait: time.Second, deadline: 20 * time.Millisecond, logf: (&lines{}).logf})
		if err != nil {
			t.Fatal(err)
		}
		began := time.Now()
		tk.round(context.Background())
		if took := time.Since(began); took != 40*time.Millisecond {
			t.Fatalf("two reads that hang took the round %v, want 40ms", took)
		}
		if b.count("ScanExpired") != 1 || b.count("ScanDraining") != 1 {
			t.Fatalf("the round scanned %d and %d times", b.count("ScanExpired"), b.count("ScanDraining"))
		}
	})
}

// leaseLogFunc is a LeaseLog that publishes nothing.
type leaseLogFunc func(string, []byte) Waiter

func (f leaseLogFunc) Publish(lease string, data []byte) Waiter { return answered{} }
func (f leaseLogFunc) Resume(string)                            {}

// TestAPendingSweepWhoseReadHangsGoesOn: the pending work's read of its
// packs returns at its deadline, and the sweep goes on to drop what
// retired leases staged.
func TestAPendingSweepWhoseReadHangsGoesOn(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		b := &blocking{}
		p, err := NewPending(PendingConfig{Store: b, Records: &fakeRecords{}, Every: time.Hour, Limit: 1, Wait: time.Second,
			Alert: func(string, string) {}, deadline: 20 * time.Millisecond, logf: (&lines{}).logf})
		if err != nil {
			t.Fatal(err)
		}
		began := time.Now()
		p.sweep(context.Background())
		if took := time.Since(began); took != 40*time.Millisecond {
			t.Fatalf("two reads that hang took the sweep %v, want 40ms", took)
		}
		if b.count("PendingPacks") != 1 || b.count("RetiredStaged") != 1 {
			t.Fatalf("the sweep read %d and %d times", b.count("PendingPacks"), b.count("RetiredStaged"))
		}
	})
}

// TestAWedgedRoundFailsAMemberWhoseSourceFailed: a member whose source
// has failed waits for its round to end before it returns; a round wedged
// meanwhile fails it as well, so it returns rather than waiting for ever.
func TestAWedgedRoundFailsAMemberWhoseSourceFailed(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		w := newWedged(t)
		rt, ms, refs := offline(t, 1, func(c *Config) {
			c.CommitEvery, c.stall, c.logf = 5*time.Millisecond, 300*time.Millisecond, (&lines{}).logf
		})
		ms.onCommit = w.commit
		began := time.Now()
		err := rt.Run(context.Background(), failingSource{d: on(t, refs[0], settle(1, "a", 40, 0)), after: w.entered})
		if took := time.Since(began); !errors.Is(err, ErrCommitStalled) || took != 375*time.Millisecond {
			t.Fatalf("Run returned %v after %v, want 375ms", err, took)
		}
	})
}

// failingSource delivers its record, and fails once after is closed.
type failingSource struct {
	d     *fakeDelivery
	after chan struct{}
}

func (s failingSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	handle(ctx, s.d)
	<-s.after
	return errors.New("the subscription failed")
}

// TestALongRoundThatMakesProgressRunsOn: the watchdog reads progress, not
// a round's length. A backlog of many dirty leases, one commit a lease
// here, each commit under the limit but the round many times past it, as
// a thousand leases in batches of a hundred at twelve seconds a commit
// would be, runs to its end: every record is acknowledged and Run is not
// failed. TestAWedgedRoundFailsTheMember is the other side: one commit that
// never returns trips it.
func TestALongRoundThatMakesProgressRunsOn(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		const stall, leases, slow = 1500 * time.Millisecond, 10, 250 * time.Millisecond
		l, began := &lines{}, time.Now()
		rt, ms, refs := offline(t, leases, func(c *Config) {
			c.MaxBatch, c.CommitEvery, c.stall, c.slowRound, c.logf = 1, 5*time.Millisecond, stall, stall, l.logf
		})
		ms.onCommit = func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			time.Sleep(slow)
			return nil, time.Time{}, nil, false
		}
		var ds []*fakeDelivery
		for _, ref := range refs {
			ds = append(ds, on(t, ref, settle(1, "a", 40, 0)))
		}
		// Every lease dirty before the first round, which so commits them all.
		handleAll(rt, ds...)
		if took := time.Since(began); took != 0 {
			t.Fatalf("the records took %v to handle", took)
		}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		done := make(chan error, 1)
		go func() { done <- rt.Run(ctx, fakeSource{}) }()
		for n := range leases + 1 {
			// The round begins at 5 ms, and one more lease is done every slow.
			time.Sleep(map[bool]time.Duration{true: 6 * time.Millisecond, false: slow}[n == 0])
			select {
			case err := <-done:
				t.Fatalf("Run returned %v with %v acknowledged", err, acks(ds...))
			default:
			}
			if got := acks(ds...); slices.Max(got) > 1 || sumOf(got) != n {
				t.Fatalf("%v acknowledged after %d commits", got, n)
			}
		}
		cancel()
		if err := atOnce(t, "Run, its context ended", done); err != nil {
			t.Fatalf("Run returned %v", err)
		}
		// The round was past the limit: it is logged as slow past it.
		if got := l.with("auditor: a round of commits took "); len(got) != 1 ||
			!strings.Contains(got[0], " took 2.5s (10 commits; slow past 1.5s)") || len(l.with("has been under way")) != 0 {
			t.Fatalf("logged %q", l.got)
		}
	})
}

func sumOf(ns []int) int {
	total := 0
	for _, n := range ns {
		total += n
	}
	return total
}

// deafStore is a store whose FindLease, or Load, waits until wedge is
// closed, whatever its context, once entered has been closed; the rest
// answer at once, as blocking's do not: Load finds a lease of nothing, and
// a reap is refused, after reapTakes.
type deafStore struct {
	*blocking
	deafFind, deafLoad bool
	wedge, entered     chan struct{}
	enter              sync.Once
	reapTakes          time.Duration
}

func (d *deafStore) deaf() {
	d.enter.Do(func() { close(d.entered) })
	<-d.wedge
}

func (d *deafStore) FindLease(ctx context.Context, id string) (store.LeaseRef, error) {
	if d.deafFind {
		d.deaf()
	}
	return store.LeaseRef{Workspace: "w", LeaseID: id}, nil
}

func (d *deafStore) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	if d.deafLoad {
		d.deaf()
	}
	return store.Loaded{}, errInjected
}

func (d *deafStore) Reap(ctx context.Context, _ store.LeaseRef, _ int64, _ time.Time, _ store.ReapRow) (store.Refusal, time.Time, error) {
	time.Sleep(d.reapTakes)
	return store.RefusedNotDue, time.Time{}, nil
}

// TestAWedgedReadInAHandlerFailsTheMember: a handler that reads a lease it
// does not know, its FindLease or its Load deaf to its context, holds the
// lease, which every round passes by, and so is outside any round; the
// watchdog, which reads the calls under way wherever they were made, fails
// the member all the same.
func TestAWedgedReadInAHandlerFailsTheMember(t *testing.T) {
	for _, find := range []bool{true, false} {
		t.Run(map[bool]string{true: "find lease", false: "load"}[find], func(t *testing.T) {
			s := &deafStore{blocking: &blocking{}, deafFind: find, deafLoad: !find, wedge: make(chan struct{}),
				entered: make(chan struct{})}
			t.Cleanup(func() { close(s.wedge) })
			l := &lines{}
			rt, err := New(Config{Store: s, CommitEvery: 5 * time.Millisecond, MaxBatch: 1, Retry: time.Millisecond,
				MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second, stall: 300 * time.Millisecond, logf: l.logf,
				calls: newInFlight()})
			if err != nil {
				t.Fatal(err)
			}
			data, err := encodeSettle("lease-1")
			if err != nil {
				t.Fatal(err)
			}
			d := &fakeDelivery{lease: "lease-1", data: data, at: start}
			var runErr error
			within(t, "Run with a wedged handler", func() { runErr = rt.Run(context.Background(), leftSource{d: d}) })
			<-s.entered
			if !errors.Is(runErr, ErrCommitStalled) {
				t.Fatalf("Run returned %v", runErr)
			}
			op := map[bool]string{true: "find lease", false: "load"}[find]
			if got := l.with("auditor: a spanner " + op + " has been under way "); len(got) != 1 {
				t.Fatalf("logged %q", l.got)
			}
		})
	}
}

// encodeSettle is a settle record of lease.
func encodeSettle(lease string) ([]byte, error) {
	r := settle(1, "a", 40, 0)
	r.Lease = lease
	return record.Encode(r)
}

// TestAWedgedReadInARecoveryFailsTheMember: a lease read again after a
// commit whose outcome is unknown is read in a worker of its own, outside
// any round; its Load deaf to its context fails the member.
func TestAWedgedReadInARecoveryFailsTheMember(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.failCommit = 1
	h, l := &deafLoads{hanging: hanging{flaky: f.store}, wedge: make(chan struct{}), entered: make(chan struct{})}, &lines{}
	t.Cleanup(func() { close(h.wedge) })
	rt := f.runtime(func(c *Config) {
		c.Store, c.CommitEvery, c.stall, c.logf, c.calls = h, 5*time.Millisecond, 300*time.Millisecond, l.logf, newInFlight()
	})
	d := on(t, f.ref, settle(1, "a", 40, 0))
	var err error
	within(t, "Run with a wedged recovery", func() { err = rt.Run(context.Background(), fakeSource{ds: []*fakeDelivery{d}}) })
	<-h.entered
	if !errors.Is(err, ErrCommitStalled) || d.acked() != 0 {
		t.Fatalf("Run returned %v; the record acknowledged %d times", err, d.acked())
	}
	if got := l.with("auditor: a spanner load has been under way "); len(got) != 1 {
		t.Fatalf("logged %q", l.got)
	}
}

// deafLoads is hanging whose every Load after the first waits until wedge
// is closed, whatever its context.
type deafLoads struct {
	hanging
	loads          atomic.Int32
	wedge, entered chan struct{}
	enter          sync.Once
}

func (h *deafLoads) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	if h.loads.Add(1) > 1 {
		h.enter.Do(func() { close(h.entered) })
		<-h.wedge
		return store.Loaded{}, errInjected
	}
	return h.hanging.Load(ctx, ref)
}

// TestManyCallsUnderTheirDeadlineDoNotTrip: twenty reaps one after another,
// as a draining lease's handler makes when many holds are due, each well
// under the limit (a fifth of it) and all of them four times past it, as
// twenty reaps at four seconds each are past a minute, never fail the member: the watchdog reads
// each call's age, not the work's.
func TestManyCallsUnderTheirDeadlineDoNotTrip(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		const stall = 600 * time.Millisecond
		s := &deafStore{blocking: &blocking{}, reapTakes: stall / 5}
		rt, err := New(Config{Store: s, CommitEvery: time.Hour, MaxBatch: 1, Retry: time.Millisecond, MaxLife: time.Minute,
			Records: &fakeRecords{}, Wait: time.Second, stall: stall, logf: (&lines{}).logf, calls: newInFlight()})
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		go func() { done <- rt.Run(ctx, fakeSource{}) }()
		began := time.Now()
		for range 20 {
			if _, _, err := rt.cfg.Store.Reap(ctx, store.LeaseRef{LeaseID: "l"}, 1, time.Time{}, store.ReapRow{}); err != nil {
				t.Fatal(err)
			}
		}
		if took := time.Since(began); took != 4*stall {
			t.Fatalf("the reaps took %v, want four times the limit", took)
		}
		synctest.Wait()
		select {
		case err := <-done:
			t.Fatalf("Run returned %v", err)
		default:
		}
		cancel()
		if err := atOnce(t, "Run, its context ended", done); err != nil {
			t.Fatal(err)
		}
	})
}

// deafParts is the ticker's, the pending work's and the stager's store, one
// of whose calls, deaf, waits until wedge is closed, whatever its context.
// The ticker's scan for expired leases finds one, so that it marks it
// draining.
type deafParts struct {
	*blocking
	deaf    string
	wedge   chan struct{}
	entered chan struct{}
	enter   sync.Once
}

func (d *deafParts) maybe(name string) {
	if d.deaf == name {
		d.enter.Do(func() { close(d.entered) })
		<-d.wedge
	}
}

func (d *deafParts) ScanExpired(context.Context, time.Time, int) ([]store.Expired, time.Time, error) {
	d.maybe("ScanExpired")
	return []store.Expired{{Ref: store.LeaseRef{LeaseID: "lease-1"}}}, time.Time{}, nil
}

func (d *deafParts) AuditorMarkDraining(context.Context, store.LeaseRef, time.Time) (bool, time.Time, error) {
	d.maybe("AuditorMarkDraining")
	return true, time.Time{}, nil
}

func (d *deafParts) ScanDraining(context.Context, string, store.LeaseRef, int) ([]store.LeaseRef, error) {
	d.maybe("ScanDraining")
	return nil, nil
}

func (d *deafParts) PendingPacks(context.Context, store.PendingPack, int) ([]store.PendingPack, error) {
	d.maybe("PendingPacks")
	return nil, nil
}

func (d *deafParts) RetiredStaged(context.Context, int) ([]store.StagedKey, error) { return nil, nil }

func (d *deafParts) DropStaged(context.Context, ...store.StagedKey) error { return nil }

func (d *deafParts) StageRecords(_ context.Context, rs []store.StagedRecord) ([]error, error) {
	d.maybe("StageRecords")
	return make([]error, len(rs)), nil
}

// TestAWedgedCallOfAnyPartFailsTheMember: every auditor part notes its
// Store calls under way in the one set the runtime's watchdog reads, so a
// call deaf to its context in the ticker (each of its three), the pending
// work or the stager fails the member as one of the runtime's does: Run
// returns ErrCommitStalled, which fails the process and exits it within
// service.FailStop (TestAFailedProcessExitsThoughAPartIsWedged).
func TestAWedgedCallOfAnyPartFailsTheMember(t *testing.T) {
	for _, c := range []struct{ deaf, op string }{
		{"ScanExpired", "scan expired"},
		{"AuditorMarkDraining", "mark draining"},
		{"ScanDraining", "scan draining"},
		{"PendingPacks", "pending packs"},
		{"StageRecords", "stage records"},
	} {
		t.Run(c.deaf, func(t *testing.T) {
			bubble.Test(t, func(t *testing.T) {
				calls, l := newInFlight(), &lines{}
				d := &deafParts{blocking: &blocking{}, deaf: c.deaf, wedge: make(chan struct{}), entered: make(chan struct{})}
				t.Cleanup(func() { close(d.wedge) })
				rt, err := New(Config{Store: &blocking{}, CommitEvery: time.Hour, MaxBatch: 1, Retry: time.Millisecond,
					MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second, stall: 300 * time.Millisecond,
					logf: l.logf, calls: calls})
				if err != nil {
					t.Fatal(err)
				}
				ctx, cancel := context.WithCancel(context.Background())
				defer cancel()
				switch c.deaf {
				case "PendingPacks":
					p, err := NewPending(PendingConfig{Store: d, Records: &fakeRecords{}, Every: time.Hour, Limit: 1,
						Wait: time.Second, Alert: func(string, string) {}, logf: l.logf, calls: calls})
					if err != nil {
						t.Fatal(err)
					}
					go func() { _ = p.Run(ctx) }()
				case "StageRecords":
					s, err := newStager(d, func(string, string) {}, calls)
					if err != nil {
						t.Fatal(err)
					}
					go func() {
						_, _ = s.store.StageRecords(ctx, []store.StagedRecord{{Ref: store.LeaseRef{LeaseID: "lease-1"}}})
					}()
				default:
					tk, err := NewTicker(TickerConfig{Store: d, Log: leaseLogFunc(nil), Region: "r", Every: time.Hour, Limit: 1,
						Wait: time.Second, logf: l.logf, calls: calls})
					if err != nil {
						t.Fatal(err)
					}
					go func() { _ = tk.Run(ctx) }()
				}
				began := time.Now()
				runErr := rt.Run(ctx, fakeSource{})
				<-d.entered
				// The watchdog looks four times a limit: at 300 ms the call is at
				// its limit, not past it.
				if took := time.Since(began); !errors.Is(runErr, ErrCommitStalled) || took != 375*time.Millisecond {
					t.Fatalf("Run returned %v after %v, want 375ms", runErr, took)
				}
				if got := l.with("auditor: a spanner " + c.op + " has been under way "); len(got) != 1 {
					t.Fatalf("logged %q", l.got)
				}
			})
		})
	}
}

// TestTheOldestCallIsTheOneWatched: of the calls under way, the watchdog is
// given the one that began first, whichever end meanwhile.
func TestTheOldestCallIsTheOneWatched(t *testing.T) {
	bubble.Test(t, func(t *testing.T) {
		calls, began := newInFlight(), time.Now()
		want := func(op string, after time.Duration) {
			t.Helper()
			if got, at, ok := calls.oldest(); !ok || got != op || at.Sub(began) != after {
				t.Fatalf("the oldest: %q, begun after %v, %v; want %q after %v", got, at.Sub(began), ok, op, after)
			}
		}
		load := calls.start("load")
		time.Sleep(time.Second)
		commit := calls.start("commit")
		time.Sleep(time.Second)
		find := calls.start("find lease")
		want("load", 0)
		commit()
		want("load", 0)
		load()
		want("find lease", 2*time.Second)
		find()
		if op, _, ok := calls.oldest(); ok {
			t.Fatalf("%q is under way once every call has ended", op)
		}
	})
}

// TestEveryPartNotesItsCallsInTheProcessSet: by default every part's calls
// go to the one process-wide set the runtime's watchdog reads.
func TestEveryPartNotesItsCallsInTheProcessSet(t *testing.T) {
	b := &blocking{}
	rt, err := New(Config{Store: b, CommitEvery: time.Hour, MaxBatch: 1, Retry: time.Millisecond, MaxLife: time.Minute,
		Records: &fakeRecords{}, Wait: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	tk, err := NewTicker(TickerConfig{Store: b, Log: leaseLogFunc(nil), Region: "r", Every: time.Hour, Limit: 1, Wait: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	p, err := NewPending(PendingConfig{Store: b, Records: &fakeRecords{}, Every: time.Hour, Limit: 1, Wait: time.Second,
		Alert: func(string, string) {}})
	if err != nil {
		t.Fatal(err)
	}
	s, err := NewStager(b, func(string, string) {})
	if err != nil {
		t.Fatal(err)
	}
	for name, got := range map[string]*inFlight{
		"runtime": rt.calls,
		"ticker":  tk.cfg.Store.(boundTickStore).calls,
		"pending": p.cfg.Store.(boundPendingStore).calls,
		"stager":  s.store.(boundStagingStore).calls,
	} {
		if got != processCalls {
			t.Fatalf("the %s notes its calls in %p, not the process's %p", name, got, processCalls)
		}
	}
}

type nilGRPCStatusErr struct{}

func (nilGRPCStatusErr) Error() string              { return "nil grpc status" }
func (nilGRPCStatusErr) GRPCStatus() *status.Status { return nil }

type okGRPCStatusErr struct{}

func (okGRPCStatusErr) Error() string              { return "non-nil ok status" }
func (okGRPCStatusErr) GRPCStatus() *status.Status { return status.New(codes.OK, "ok") }

func TestCommitErrorClassificationAndClass(t *testing.T) {
	cases := []struct {
		name      string
		err       error
		wantLocal bool
		wantClass string
	}{
		{"nil", nil, false, "other"},
		{"plain", errors.New("ws-secret boom"), false, "other"},
		{"wrapped plain", fmt.Errorf("wrap: %w", errors.New("boom")), false, "other"},
		{"nil grpc status bare", nilGRPCStatusErr{}, false, "other"},
		{"nil grpc status wrapped", fmt.Errorf("wrap: %w", nilGRPCStatusErr{}), false, "other"},
		{"local bare", store.LocalError{Err: errors.New("bad ws-secret")}, true, "local"},
		{"local wrapped", fmt.Errorf("wrap: %w", store.LocalError{Err: errors.New("bad")}), true, "local"},
		{"local nil err", store.LocalError{}, true, "local"},
		{"credit rows incomplete", store.ErrCreditRowsIncomplete, false, "other"},
		{"credit rows changed", store.ErrCreditRowsChanged, false, "other"},
		{"write lease row anomaly", errors.New("store: lease changed inside its commit's transaction"), false, "other"},
		{"context canceled", context.Canceled, false, "Canceled"},
		{"context deadline", context.DeadlineExceeded, false, "DeadlineExceeded"},
		{"wrapped deadline", fmt.Errorf("wrap: %w", context.DeadlineExceeded), false, "DeadlineExceeded"},
		{"spanner canceled", spanner.ToSpannerError(context.Canceled), false, "Canceled"},
		{"spanner deadline", spanner.ToSpannerError(context.DeadlineExceeded), false, "DeadlineExceeded"},
		{"invalid argument", status.Error(codes.InvalidArgument, "bad"), true, "InvalidArgument"},
		{"invalid argument wrapped", fmt.Errorf("wrap: %w", status.Error(codes.InvalidArgument, "bad")), true, "InvalidArgument"},
		{"failed precondition", status.Error(codes.FailedPrecondition, "pre"), true, "FailedPrecondition"},
		{"out of range", status.Error(codes.OutOfRange, "oor"), true, "OutOfRange"},
		{"spanner invalid argument", spanner.ToSpannerError(status.Error(codes.InvalidArgument, "bad")), true, "InvalidArgument"},
		{"aborted", status.Error(codes.Aborted, "abort"), false, "Aborted"},
		{"unavailable", status.Error(codes.Unavailable, "down"), false, "Unavailable"},
		{"resource exhausted", status.Error(codes.ResourceExhausted, "quota"), false, "ResourceExhausted"},
		{"grpc deadline", status.Error(codes.DeadlineExceeded, "slow"), false, "DeadlineExceeded"},
		{"grpc canceled", status.Error(codes.Canceled, "cancel"), false, "Canceled"},
		{"internal", status.Error(codes.Internal, "int"), false, "Internal"},
		{"grpc unknown", status.Error(codes.Unknown, "unk"), false, "Unknown"},
		{"spanner unknown status", spanner.ToSpannerError(status.Error(codes.Unknown, "unk")), false, "Unknown"},
		{"spanner unknown plain", spanner.ToSpannerError(errors.New("unk")), false, "Unknown"},
		{"permission denied", status.Error(codes.PermissionDenied, "perm"), false, "PermissionDenied"},
		{"unauthenticated", status.Error(codes.Unauthenticated, "auth"), false, "Unauthenticated"},
		{"not found", status.Error(codes.NotFound, "nf"), false, "NotFound"},
		{"already exists", status.Error(codes.AlreadyExists, "ae"), false, "AlreadyExists"},
		{"data loss", status.Error(codes.DataLoss, "dl"), false, "DataLoss"},
		{"unimplemented", status.Error(codes.Unimplemented, "ui"), false, "Unimplemented"},
		{"non-nil ok", okGRPCStatusErr{}, false, "OK"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := isRequestLocalCommitErr(tc.err); got != tc.wantLocal {
				t.Errorf("isRequestLocalCommitErr(%v) = %v, want %v", tc.err, got, tc.wantLocal)
			}
			if got := errorClass(tc.err); got != tc.wantClass {
				t.Errorf("errorClass(%v) = %q, want %q", tc.err, got, tc.wantClass)
			}
		})
	}
}

func TestRealOutputAuditorFilterPredicates(t *testing.T) {
	l := &lines{}
	b := bound{d: time.Second, j: newJournal(l.logf)}
	b.failed(context.Background(), "commit", "", store.LocalError{Err: errors.New("ws-secret payload")})
	if got := l.with("auditor: spanner commit failed:"); len(got) != 1 || got[0] != "auditor: spanner commit failed: local" {
		t.Fatalf("bound.failed output = %q", l.got)
	}
	if strings.Contains(l.got[0], "ws-secret") {
		t.Fatalf("bound.failed leaked error text: %q", l.got[0])
	}

	// Slow-round diagnostic line from Runtime.round.
	rl := &lines{}
	base := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
	var step atomic.Int64
	rt, err := New(Config{
		Store:       &blocking{},
		CommitEvery: time.Hour,
		MaxBatch:    10,
		Retry:       time.Millisecond,
		MaxLife:     time.Minute,
		Records:     &fakeRecords{},
		Wait:        time.Second,
		slowRound:   5 * time.Millisecond,
		logf:        rl.logf,
		calls:       newInFlight(),
		Clock: func() time.Time {
			if step.Add(1) == 1 {
				return base
			}
			return base.Add(25 * time.Millisecond)
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	rt.round(context.Background())
	if got := rl.with("auditor: a round of commits took "); len(got) != 1 || !strings.Contains(got[0], "(0 commits; slow past 5ms)") {
		t.Fatalf("round output = %q", rl.got)
	}

	// Watchdog line from Runtime.watch, at its first look: the call began a
	// second before it.
	bubble.Test(t, func(t *testing.T) {
		wl := &lines{}
		calls := newInFlight()
		defer calls.start("commit")()
		time.Sleep(time.Second)
		wrt, err := New(Config{
			Store:       &blocking{},
			CommitEvery: time.Hour,
			MaxBatch:    1,
			Retry:       time.Millisecond,
			MaxLife:     time.Minute,
			Records:     &fakeRecords{},
			Wait:        time.Second,
			stall:       8 * time.Millisecond,
			logf:        wl.logf,
			calls:       calls,
		})
		if err != nil {
			t.Fatal(err)
		}
		ctx, cancel := context.WithCancel(context.Background())
		defer cancel()
		stalled, done := make(chan struct{}), make(chan struct{})
		defer close(done)
		began := time.Now()
		go wrt.watch(cancel, stalled, done)
		within(t, "the watchdog", func() { <-stalled })
		if took := time.Since(began); took != 2*time.Millisecond {
			t.Fatalf("the watchdog took %v, want its first look, a quarter of 8ms", took)
		}
		synctest.Wait()
		if ctx.Err() == nil {
			t.Fatal("the watchdog did not stop the member")
		}
		want := []string{"auditor: a spanner commit has been under way 1.002s, past 8ms: the member stops so that the " +
			"others take its leases"}
		if !slices.Equal(wl.got, want) {
			t.Fatalf("watch output = %q, want %q", wl.got, want)
		}
	})
}
