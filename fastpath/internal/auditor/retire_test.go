package auditor

import (
	"context"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"

	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// fakeRetireStore implements Store for retirement sweep unit tests.
type fakeRetireStore struct {
	*blocking
	mu        sync.Mutex
	pages     [][]store.LeaseRef
	scanErrAt int // 1-based ScanUnretired call that returns an error; 0 means none
	scanCalls int
	results   map[store.LeaseRef]store.RetireResult
	errs      map[store.LeaseRef]error
	retired   []store.LeaseRef
	onScan    func(call int)
	onRetire  func(ref store.LeaseRef)
}

func (f *fakeRetireStore) ScanUnretired(_ context.Context, after store.LeaseRef, limit int) ([]store.LeaseRef, error) {
	f.mu.Lock()
	f.scanCalls++
	call := f.scanCalls
	hook := f.onScan
	fail := f.scanErrAt > 0 && call == f.scanErrAt
	pages := f.pages
	f.mu.Unlock()
	if hook != nil {
		hook(call)
	}
	if fail {
		return nil, errInjected
	}
	if len(pages) == 0 {
		return nil, nil
	}
	// Flatten pages and return items strictly after `after`, up to limit.
	var all []store.LeaseRef
	for _, p := range pages {
		all = append(all, p...)
	}
	var out []store.LeaseRef
	for _, r := range all {
		if r.Workspace > after.Workspace || (r.Workspace == after.Workspace && r.LeaseID > after.LeaseID) {
			out = append(out, r)
			if len(out) == limit {
				break
			}
		}
	}
	return out, nil
}

func (f *fakeRetireStore) RetireLease(_ context.Context, ref store.LeaseRef) (store.RetireResult, error) {
	f.mu.Lock()
	f.retired = append(f.retired, ref)
	res := f.results[ref]
	err := f.errs[ref]
	hook := f.onRetire
	f.mu.Unlock()
	if hook != nil {
		hook(ref)
	}
	if err != nil {
		return store.RetireResult{}, err
	}
	return res, nil
}

func (f *fakeRetireStore) scans() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.scanCalls
}

func (f *fakeRetireStore) attempts() []store.LeaseRef {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.retired)
}

type recordedAlert struct {
	subject string
	what    string
}

func newRetireTestRuntime(t *testing.T, st Store, clock *fakeClock, changes ...func(*Config)) (*Runtime, *lines, *[]recordedAlert, *sync.Mutex) {
	t.Helper()
	l := &lines{}
	var amu sync.Mutex
	var alerts []recordedAlert
	cfg := Config{
		Store:        st,
		Region:       "us-central1",
		Skew:         2 * time.Second,
		CommitEvery:  time.Hour,
		MaxBatch:     10,
		Retry:        time.Millisecond,
		ForgetAfter:  time.Hour,
		Grace:        time.Minute,
		MaxLife:      5 * time.Minute,
		DrainOverdue: 10 * time.Minute,
		Records:      &fakeRecords{},
		Wait:         time.Second,
		Clock:        clock.now,
		Alert: func(subject, what string) {
			amu.Lock()
			defer amu.Unlock()
			alerts = append(alerts, recordedAlert{subject: subject, what: what})
		},
		logf:  l.logf,
		calls: newInFlight(),
	}
	for _, change := range changes {
		change(&cfg)
	}
	rt, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	return rt, l, &alerts, &amu
}

// TestRetireSweepScheduleWithInjectedClock verifies DefaultRetireEvery (1m),
// clock-based scheduling boundaries, clock-backward handling, and Run's
// channel-driven retirement loop and clean shutdown.
func TestRetireSweepScheduleWithInjectedClock(t *testing.T) {
	if DefaultRetireEvery != time.Minute {
		t.Fatalf("DefaultRetireEvery = %v, want 1m", DefaultRetireEvery)
	}
	if _, err := New(Config{Store: &blocking{}, Region: "us-central1", CommitEvery: time.Second, MaxBatch: 1, Retry: time.Millisecond,
		MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second, RetireEvery: -time.Second}); err == nil {
		t.Fatal("negative RetireEvery accepted")
	}
	if _, err := New(Config{Store: &blocking{}, Region: "us-central1", CommitEvery: time.Second, MaxBatch: 1, Retry: time.Millisecond,
		MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second, RetireLimit: -1}); err == nil {
		t.Fatal("negative RetireLimit accepted")
	}
	if _, err := New(Config{Store: &blocking{}, Region: "us-central1", CommitEvery: time.Second, MaxBatch: 1, Retry: time.Millisecond,
		MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second, RetireOverdue: -time.Second}); err == nil {
		t.Fatal("negative RetireOverdue accepted")
	}

	ctx := context.Background()
	for _, every := range []time.Duration{0, 15 * time.Second} {
		wantEvery := every
		if wantEvery == 0 {
			wantEvery = DefaultRetireEvery
		}
		clock := &fakeClock{t: start}
		st := &fakeRetireStore{blocking: &blocking{}}
		rt, _, _, _ := newRetireTestRuntime(t, st, clock, func(c *Config) { c.RetireEvery = every })
		for _, step := range []struct {
			at    time.Duration
			scans int
			fail  bool
		}{
			{0, 1, false},
			{time.Second, 1, false},
			{wantEvery / 2, 1, false},
			{wantEvery - time.Nanosecond, 1, false},
			{wantEvery, 2, true}, // failed scan still advances the schedule
			{wantEvery + time.Second, 2, false},
			{2*wantEvery - time.Nanosecond, 2, false},
			{2 * wantEvery, 3, false},
			{5 * wantEvery, 4, false},
			{5*wantEvery + time.Second, 4, false},
			{wantEvery, 5, false}, // clock moved back: sweeps immediately
			{wantEvery + time.Second, 5, false},
		} {
			clock.mu.Lock()
			clock.t = start.Add(step.at)
			clock.mu.Unlock()
			st.mu.Lock()
			if step.fail {
				st.scanErrAt = st.scanCalls + 1
			} else {
				st.scanErrAt = 0
			}
			st.mu.Unlock()
			rt.retireIfDue(ctx)
			if got := st.scans(); got != step.scans {
				t.Fatalf("every %v at %v: %d scans, want %d", every, step.at, got, step.scans)
			}
		}
	}

	// Verify Run runs the sweep periodically beside commits using the injected
	// clock and waits for an in-flight retirement call before returning on stop.
	clock := &fakeClock{t: start}
	tick := make(chan time.Time)
	clockRead := make(chan time.Time, 16)
	sweepLogged := make(chan struct{}, 4)
	inRetire := make(chan struct{})
	releaseRetire := make(chan struct{})
	var retireFinished atomic.Bool
	var retireCount atomic.Int32
	ref := store.LeaseRef{Workspace: "ws-1", LeaseID: "ls-1"}
	st := &fakeRetireStore{
		blocking: &blocking{},
		pages:    [][]store.LeaseRef{{ref}},
		results:  map[store.LeaseRef]store.RetireResult{ref: {Outcome: store.RetireRetired}},
		onRetire: func(store.LeaseRef) {
			if retireCount.Add(1) == 2 {
				close(inRetire)
				<-releaseRetire
				retireFinished.Store(true)
			}
		},
	}
	rt, l, _, _ := newRetireTestRuntime(t, st, clock, func(c *Config) {
		c.RetireTick = tick
		c.Clock = func() time.Time {
			now := clock.now()
			clockRead <- now
			return now
		}
		origLog := c.logf
		c.logf = func(format string, args ...any) {
			origLog(format, args...)
			if strings.HasPrefix(format, "auditor: retire sweep:") {
				sweepLogged <- struct{}{}
			}
		}
	})
	_ = l
	runCtx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- rt.Run(runCtx, fakeSource{}) }()
	// Run initializes retireLast from Clock before starting runRetire.
	<-clockRead

	// Before a minute has passed, waking the loop runs no sweep.
	for _, at := range []time.Duration{0, 30 * time.Second, time.Minute - time.Nanosecond} {
		clock.mu.Lock()
		clock.t = start.Add(at)
		clock.mu.Unlock()
		tick <- start.Add(at)
		if got := <-clockRead; !got.Equal(start.Add(at)) {
			t.Fatalf("clockRead = %v, want %v", got, start.Add(at))
		}
	}
	if got := st.scans(); got != 0 {
		t.Fatalf("swept before RetireEvery elapsed: %d scans", got)
	}

	// At 1 minute, the sweep runs once.
	clock.mu.Lock()
	clock.t = start.Add(time.Minute)
	clock.mu.Unlock()
	tick <- start.Add(time.Minute)
	<-clockRead
	<-sweepLogged
	if got := st.scans(); got != 1 || rt.RetireCounts().Retired != 1 {
		t.Fatalf("after 1m: scans=%d counts=%+v", st.scans(), rt.RetireCounts())
	}

	// At 2 minutes, block inside RetireLease, cancel Run, and confirm Run waits
	// until RetireLease finishes before returning.
	clock.mu.Lock()
	clock.t = start.Add(2 * time.Minute)
	clock.mu.Unlock()
	tick <- start.Add(2 * time.Minute)
	<-clockRead
	<-inRetire
	cancel()
	select {
	case err := <-done:
		t.Fatalf("Run returned %v while RetireLease was still running", err)
	default:
	}
	close(releaseRetire)
	if err := <-done; err != nil {
		t.Fatalf("Run returned %v", err)
	}
	if !retireFinished.Load() {
		t.Fatal("Run returned before in-flight RetireLease finished")
	}
	if got := rt.RetireCounts(); got.Sweeps != 2 || got.Retired != 2 {
		t.Fatalf("final counts %+v, want 2 sweeps and 2 retired", got)
	}
}

// TestRetireSweepLoopStopsWakingOnAClosedTick verifies a closed RetireTick
// wakes the sweep no more: the loop waits for its context alone.
func TestRetireSweepLoopStopsWakingOnAClosedTick(t *testing.T) {
	clock := &fakeClock{t: start}
	st := &fakeRetireStore{blocking: &blocking{}}
	var reads atomic.Int32
	tick := make(chan time.Time)
	close(tick)
	rt, _, _, _ := newRetireTestRuntime(t, st, clock, func(c *Config) {
		c.RetireTick = tick
		c.RetireClock = func() time.Time {
			reads.Add(1)
			return clock.now()
		}
	})
	// The closed tick and the ended context are both ready on every pass,
	// and select picks between them at random, so a loop that swept on a
	// closed tick would read its clock in about half of these runs.
	for range 64 {
		ctx, cancel := context.WithCancel(context.Background())
		cancel()
		rt.runRetire(ctx)
	}
	if got := reads.Load(); got != 0 {
		t.Fatalf("a closed RetireTick woke the sweep: %d clock reads", got)
	}
	if got := st.scans(); got != 0 {
		t.Fatalf("a closed RetireTick ran %d scans", got)
	}
}

// TestRetireSweepCountsAndErrorHandling verifies per-lease error isolation,
// pagination across pages, per-outcome counts, cumulative RetireCounts, and
// journal logging without workspace ids.
func TestRetireSweepCountsAndErrorHandling(t *testing.T) {
	ctx := context.Background()
	clock := &fakeClock{t: start}
	refs := []store.LeaseRef{
		{Workspace: "ws-secret-1", LeaseID: "ls-1"},
		{Workspace: "ws-secret-2", LeaseID: "ls-2"},
		{Workspace: "ws-secret-3", LeaseID: "ls-3"},
		{Workspace: "ws-secret-4", LeaseID: "ls-4"},
		{Workspace: "ws-secret-5", LeaseID: "ls-5"},
		{Workspace: "ws-secret-6", LeaseID: "ls-6"},
	}
	st := &fakeRetireStore{
		blocking: &blocking{},
		pages:    [][]store.LeaseRef{refs},
		results: map[store.LeaseRef]store.RetireResult{
			refs[0]: {Outcome: store.RetireRetired},
			refs[2]: {Outcome: store.RetirePendingPack, ClosedAt: start},
			refs[3]: {Outcome: store.RetireOpenRow, OpenAuthorizationID: "gwa-4", ClosedAt: start},
			refs[4]: {Outcome: store.RetireNotEligible},
			refs[5]: {Outcome: store.RetireRetired},
		},
		errs: map[store.LeaseRef]error{
			refs[1]: errInjected,
		},
	}
	rt, l, _, _ := newRetireTestRuntime(t, st, clock, func(c *Config) { c.RetireLimit = 2 })
	got, complete := rt.sweepRetire(ctx)
	want := RetireCounts{Sweeps: 1, Listed: 6, Retired: 2, PendingPack: 1, OpenRow: 1, Skipped: 1, Failed: 1}
	if !complete || got != want {
		t.Fatalf("sweep 1: complete=%v counts=%+v, want true and %+v", complete, got, want)
	}
	if attempted := st.attempts(); !slices.Equal(attempted, refs) {
		t.Fatalf("attempted %+v, want every lease %+v despite error on ls-2", attempted, refs)
	}
	summaries := l.with("auditor: retire sweep:")
	if len(summaries) != 1 || summaries[0] != "auditor: retire sweep: listed=6 retired=2 pending_pack=1 open_row=1 skipped=1 failed=1 overdue=0 complete=true" {
		t.Fatalf("logged summaries: %q", summaries)
	}
	for _, line := range l.got {
		if strings.Contains(line, "ws-secret") {
			t.Fatalf("log line leaked workspace id: %q", line)
		}
	}

	// Second sweep fails on page 2 of ScanUnretired: page 1's two leases are
	// still processed, complete is false, and cumulative totals add up.
	st.mu.Lock()
	st.scanErrAt = st.scanCalls + 2
	st.mu.Unlock()
	got2, complete2 := rt.sweepRetire(ctx)
	want2 := RetireCounts{Sweeps: 1, Listed: 2, Retired: 1, Failed: 1}
	if complete2 || got2 != want2 {
		t.Fatalf("sweep 2: complete=%v counts=%+v, want false and %+v", complete2, got2, want2)
	}
	wantTotal := RetireCounts{Sweeps: 2, Listed: 8, Retired: 3, PendingPack: 1, OpenRow: 1, Skipped: 1, Failed: 2}
	if total := rt.RetireCounts(); total != wantTotal {
		t.Fatalf("cumulative counts %+v, want %+v", total, wantTotal)
	}
}

// TestRetireSweepOverduePageNamesOpenRow verifies that a closed lease kept by
// an open row pages AlertRetireOverdue once at closed_at + RetireOverdue (not
// before, not again on repeat sweeps or after incomplete sweeps, and never
// when RetireOverdue is 0 or when kept only by a pending pack), with the
// subject naming both the lease and the open row's authorization id and never
// the workspace id.
func TestRetireSweepOverduePageNamesOpenRow(t *testing.T) {
	ctx := context.Background()
	refOpen := store.LeaseRef{Workspace: "ws-secret-open", LeaseID: "ls-kept"}
	refPack := store.LeaseRef{Workspace: "ws-secret-pack", LeaseID: "ls-pack"}
	authID := "gwa-keeper-1"

	clock := &fakeClock{t: start}
	st := &fakeRetireStore{
		blocking: &blocking{},
		pages:    [][]store.LeaseRef{{refOpen, refPack}},
		results: map[store.LeaseRef]store.RetireResult{
			refOpen: {Outcome: store.RetireOpenRow, OpenAuthorizationID: authID, ClosedAt: start},
			refPack: {Outcome: store.RetirePendingPack, ClosedAt: start},
		},
	}
	rt, _, alerts, amu := newRetireTestRuntime(t, st, clock, func(c *Config) {
		c.RetireOverdue = 45 * time.Minute
		c.RetireLimit = 1
	})
	snapshotAlerts := func() []recordedAlert {
		amu.Lock()
		defer amu.Unlock()
		return slices.Clone(*alerts)
	}

	// 1ns before RetireOverdue: no alert.
	clock.advance(45*time.Minute - time.Nanosecond)
	if c, ok := rt.sweepRetire(ctx); !ok || c.Overdue != 0 || len(snapshotAlerts()) != 0 {
		t.Fatalf("before RetireOverdue: ok=%v counts=%+v alerts=%+v", ok, c, snapshotAlerts())
	}

	// At closed_at + RetireOverdue: paged once for refOpen (not refPack).
	clock.advance(time.Nanosecond)
	c, ok := rt.sweepRetire(ctx)
	got := snapshotAlerts()
	if !ok || c.Overdue != 1 || len(got) != 1 {
		t.Fatalf("at RetireOverdue: ok=%v counts=%+v alerts=%+v", ok, c, got)
	}
	if got[0].what != AlertRetireOverdue || got[0].what == AlertDrainOverdue ||
		AlertKind(got[0].what) != "retire_overdue" ||
		got[0].subject != keptLeaseSubject(refOpen.LeaseID, authID) ||
		!strings.Contains(got[0].subject, refOpen.LeaseID) ||
		!strings.Contains(got[0].subject, authID) ||
		strings.Contains(got[0].subject, "ws-secret") {
		t.Fatalf("unexpected alert: %+v", got[0])
	}

	// Subsequent sweep while still kept: not paged again.
	clock.advance(time.Minute)
	if c, ok := rt.sweepRetire(ctx); !ok || c.Overdue != 0 || len(snapshotAlerts()) != 1 {
		t.Fatalf("repeat sweep: ok=%v counts=%+v alerts=%+v", ok, c, snapshotAlerts())
	}

	// Failed scan does not forget retireTold.
	st.mu.Lock()
	st.scanErrAt = st.scanCalls + 1
	st.mu.Unlock()
	if _, ok := rt.sweepRetire(ctx); ok {
		t.Fatal("expected incomplete sweep")
	}
	st.mu.Lock()
	st.scanErrAt = 0
	st.mu.Unlock()
	if c, ok := rt.sweepRetire(ctx); !ok || c.Overdue != 0 || len(snapshotAlerts()) != 1 {
		t.Fatalf("after failed sweep: ok=%v counts=%+v alerts=%+v", ok, c, snapshotAlerts())
	}

	// Once retired and gone from a complete sweep, retireTold forgets refOpen.
	st.mu.Lock()
	st.pages = nil
	st.mu.Unlock()
	if _, ok := rt.sweepRetire(ctx); !ok {
		t.Fatal("expected complete empty sweep")
	}
	rt.retireMu.Lock()
	keptTold := len(rt.retireTold)
	rt.retireMu.Unlock()
	if keptTold != 0 {
		t.Fatalf("retireTold still holds %d entries after complete sweep", keptTold)
	}

	// RetireOverdue == 0 disables the overdue page.
	clock0 := &fakeClock{t: start.Add(time.Hour)}
	st0 := &fakeRetireStore{
		blocking: &blocking{},
		pages:    [][]store.LeaseRef{{refOpen}},
		results:  map[store.LeaseRef]store.RetireResult{refOpen: {Outcome: store.RetireOpenRow, OpenAuthorizationID: authID, ClosedAt: start}},
	}
	rt0, _, alerts0, amu0 := newRetireTestRuntime(t, st0, clock0, func(c *Config) { c.RetireOverdue = 0 })
	rt0.sweepRetire(ctx)
	amu0.Lock()
	n0 := len(*alerts0)
	amu0.Unlock()
	if n0 != 0 {
		t.Fatalf("RetireOverdue=0 still raised %d alerts", n0)
	}
}

// TestRetireSweepEndToEndOnEmulator exercises the auditor's retirement sweep
// against the Spanner emulator: pending pack -> kept by open row -> overdue
// page naming the open row -> row settles -> retired and workspace done.
func TestRetireSweepEndToEndOnEmulator(t *testing.T) {
	if emulator == nil {
		t.Skip(skipped)
	}
	ctx := context.Background()
	db, err := emulator.Database(ctx, storetest.UniqueID("retiresweep")[:20], nil)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	f := newRuntimeFixtureOn(t, db)
	if _, _, err := f.s.SetWorkspace(ctx, f.ref.Workspace, false, store.Reason{Kind: store.HoldOperator}); err != nil {
		t.Fatal(err)
	}
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("mark draining: %v %v", ok, err)
	}
	zero := int64(0)
	packAuth, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	committed, _, err := f.s.Commit(ctx, []store.CommitRequest{{
		Ref: f.ref, Boundary: &store.Boundary{S: 0, T: time.Now().UTC()}, HoldsListedSeq: &zero,
		Winners: []store.Winner{{AuthorizationID: packAuth, Kind: "refund", RecordID: "o1"}},
	}})
	if err != nil || len(committed) != 1 || committed[0].Refused != "" {
		t.Fatalf("commit S: %+v %v", committed, err)
	}
	authID, err := store.NewAuthorizationID(f.ref.LeaseID)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.InsertMap("tr_gateway_authorization", map[string]any{
		"authorization_id": authID, "workspace_id": f.ref.Workspace, "key_hash": "kh", "model_id": "m",
		"provider": "p", "usage_type": "Credits", "estimated_microdollars": int64(1),
		"created_at": time.Now().UTC(), "lease_id": f.ref.LeaseID,
	})}); err != nil {
		t.Fatal(err)
	}
	_, read, err := f.s.ReadDrainSince(ctx, f.ref, time.Time{})
	if err != nil {
		t.Fatal(err)
	}
	lease, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	if c, err := f.s.CloseLease(ctx, f.ref, committed[0].NewVersion, read, lease.Expiry); err != nil || c.Refused != "" {
		t.Fatalf("close: %+v %v", c, err)
	}
	closedLease, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil || !closedLease.ClosedAt.Valid {
		t.Fatalf("read closed lease: %+v %v", closedLease, err)
	}
	clock := &fakeClock{t: closedLease.ClosedAt.Time.UTC()}
	rt, _, alerts, amu := newRetireTestRuntime(t, f.s, clock, func(c *Config) { c.RetireOverdue = 10 * time.Minute })

	// Sweep 1: pack still pending.
	if c, ok := rt.sweepRetire(ctx); !ok || c.PendingPack != 1 || c.Retired != 0 || c.OpenRow != 0 {
		t.Fatalf("sweep with pending pack: ok=%v %+v", ok, c)
	}

	// Mark pack done: lease stays closed and unretired because authID is open.
	if ok, err := f.s.MarkPackDone(ctx, f.ref, committed[0].NewVersion); err != nil || !ok {
		t.Fatalf("mark pack done: %v %v", ok, err)
	}

	// Sweep 2 at +5m: left for open row, not overdue yet.
	clock.advance(5 * time.Minute)
	if c, ok := rt.sweepRetire(ctx); !ok || c.OpenRow != 1 || c.Overdue != 0 || c.Retired != 0 {
		t.Fatalf("sweep at +5m: ok=%v %+v", ok, c)
	}

	// Sweep 3 at +10m: left for open row, pages AlertRetireOverdue naming authID.
	clock.advance(5 * time.Minute)
	if c, ok := rt.sweepRetire(ctx); !ok || c.OpenRow != 1 || c.Overdue != 1 || c.Retired != 0 {
		t.Fatalf("sweep at +10m: ok=%v %+v", ok, c)
	}
	amu.Lock()
	gotAlerts := slices.Clone(*alerts)
	amu.Unlock()
	if len(gotAlerts) != 1 || gotAlerts[0].what != AlertRetireOverdue ||
		AlertKind(gotAlerts[0].what) != "retire_overdue" ||
		gotAlerts[0].subject != keptLeaseSubject(f.ref.LeaseID, authID) {
		t.Fatalf("alerts at +10m: %+v", gotAlerts)
	}

	// Workspace is still not done.
	st, err := f.s.WorkspaceStatus(ctx, f.ref.Workspace)
	if err != nil {
		t.Fatal(err)
	}
	if done, _ := st.Done(); done || st.ClosedUnretired != 1 {
		t.Fatalf("workspace status before settle: %+v done=%v", st, done)
	}

	// Settle the row, then Sweep 4 retires the lease and WorkspaceStatus is done.
	if _, err := db.Apply(ctx, []*spanner.Mutation{spanner.Update("tr_gateway_authorization",
		[]string{"authorization_id", "settled"}, []any{authID, true})}); err != nil {
		t.Fatal(err)
	}
	if c, ok := rt.sweepRetire(ctx); !ok || c.Retired != 1 || c.OpenRow != 0 {
		t.Fatalf("sweep after settle: ok=%v %+v", ok, c)
	}
	st, err = f.s.WorkspaceStatus(ctx, f.ref.Workspace)
	if err != nil {
		t.Fatal(err)
	}
	if done, why := st.Done(); !done || len(why) != 0 || st.ClosedUnretired != 0 {
		t.Fatalf("workspace status after retire: %+v done=%v why=%q", st, done, why)
	}
}
