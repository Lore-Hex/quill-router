package auditor

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"os"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"cloud.google.com/go/spanner"
	"cloud.google.com/go/spanner/apiv1/spannerpb"
	"google.golang.org/api/option"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/timestamppb"

	"github.com/Lore-Hex/quill-router/fastpath/internal/record"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store"
	"github.com/Lore-Hex/quill-router/fastpath/internal/store/storetest"
)

// The runtime's tests run on the Spanner emulator, as the store's own do
// (fastpath/README.md); without it they skip, and the member's tests run.
var (
	emulator *storetest.Emulator
	skipped  string
	shared   *spanner.Client
)

func TestMain(m *testing.M) {
	ctx := context.Background()
	var err error
	if emulator, skipped, err = storetest.Start(ctx); err != nil {
		fmt.Fprintln(os.Stderr, "auditor tests:", err)
		os.Exit(1)
	}
	if emulator != nil {
		if shared, err = emulator.Database(ctx, "spike", nil); err != nil {
			fmt.Fprintln(os.Stderr, "auditor tests:", err)
			_ = emulator.Close(ctx)
			os.Exit(1)
		}
	}
	code := m.Run()
	if emulator != nil {
		shared.Close()
		if err := emulator.Close(ctx); err != nil {
			fmt.Fprintln(os.Stderr, "auditor tests: deleting the emulator's instance:", err)
			code = 1
		}
	}
	os.Exit(code)
}

var grantee = store.Owner{Node: "owner-1", Epoch: 3}

// flaky is the store, with failures the tests ask for: a call that fails
// before it reaches Spanner, or a commit that lands and then answers an
// error.
type flaky struct {
	*store.Store
	mu                             sync.Mutex
	failFind, failLoad, failCommit int
	lostCommits, lostStops         int
	lostCloses                     int
	commitErr                      error
	failLoadOf                     map[string]int // by lease ID
	// gone makes ReadLease find no lease.
	gone      bool
	failStage int
	commits   [][]store.CommitRequest
	// finding, when set, is told of each FindLease, which then waits for
	// found to close, whatever its context; staging and staged do as much
	// for StageRecords.
	finding, found  chan struct{}
	staging, staged chan struct{}
	onLoad          func(error)
}

func (f *flaky) take(n *int) bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	if *n > 0 {
		*n--
		return true
	}
	return false
}

var errInjected = errors.New("a failure the test injected")

func (f *flaky) FindLease(ctx context.Context, id string) (store.LeaseRef, error) {
	if f.finding != nil {
		select {
		case f.finding <- struct{}{}:
		default:
		}
		<-f.found
	}
	if f.take(&f.failFind) {
		return store.LeaseRef{}, errInjected
	}
	return f.Store.FindLease(ctx, id)
}

func (f *flaky) ReadLease(ctx context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	f.mu.Lock()
	gone := f.gone
	f.mu.Unlock()
	if gone {
		return store.Lease{}, time.Time{}, store.ErrNoLease
	}
	return f.Store.ReadLease(ctx, ref)
}

func (f *flaky) StageRecords(ctx context.Context, rs []store.StagedRecord) ([]error, error) {
	if f.staging != nil {
		select {
		case f.staging <- struct{}{}:
		default:
		}
		<-f.staged
	}
	if f.take(&f.failStage) {
		return nil, errInjected
	}
	return f.Store.StageRecords(ctx, rs)
}

func (f *flaky) Load(ctx context.Context, ref store.LeaseRef) (store.Loaded, error) {
	f.mu.Lock()
	of := f.failLoadOf[ref.LeaseID] > 0
	if of {
		f.failLoadOf[ref.LeaseID]--
	}
	f.mu.Unlock()
	if of || f.take(&f.failLoad) {
		return store.Loaded{}, errInjected
	}
	got, err := f.Store.Load(ctx, ref)
	if f.onLoad != nil {
		f.onLoad(err)
	}
	return got, err
}

func (f *flaky) failLoads(lease string, n int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.failLoadOf == nil {
		f.failLoadOf = map[string]int{}
	}
	f.failLoadOf[lease] = n
}

func (f *flaky) StopForGap(ctx context.Context, ref store.LeaseRef, version, seq int64) (bool, time.Time, error) {
	ok, at, err := f.Store.StopForGap(ctx, ref, version, seq)
	if err == nil && f.take(&f.lostStops) {
		return false, time.Time{}, errInjected
	}
	return ok, at, err
}

func (f *flaky) nextCommitErr() error {
	f.mu.Lock()
	err := f.commitErr
	f.mu.Unlock()
	if err != nil {
		return err
	}
	return errInjected
}

func (f *flaky) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	f.mu.Lock()
	f.commits = append(f.commits, slices.Clone(reqs))
	f.mu.Unlock()
	if f.take(&f.failCommit) {
		return nil, time.Time{}, f.nextCommitErr()
	}
	got, at, err := f.Store.Commit(ctx, reqs)
	if err == nil && f.take(&f.lostCommits) {
		return nil, time.Time{}, f.nextCommitErr()
	}
	return got, at, err
}

func (f *flaky) CloseLease(ctx context.Context, ref store.LeaseRef, version int64, drainRead, now time.Time) (store.CloseResult, error) {
	got, err := f.Store.CloseLease(ctx, ref, version, drainRead, now)
	if err == nil && f.take(&f.lostCloses) {
		return store.CloseResult{}, errInjected
	}
	return got, err
}

func (f *flaky) commitCalls() [][]store.CommitRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.commits)
}

// fakeDelivery is a record the test delivers; acks counts its
// acknowledgements.
type fakeDelivery struct {
	lease string
	data  []byte
	at    time.Time
	mu    sync.Mutex
	acks  int
	onAck func()
}

func (d *fakeDelivery) Lease() string        { return d.lease }
func (d *fakeDelivery) Data() []byte         { return d.data }
func (d *fakeDelivery) Published() time.Time { return d.at }
func (d *fakeDelivery) Ack() {
	d.mu.Lock()
	d.acks++
	cb := d.onAck
	d.mu.Unlock()
	if cb != nil {
		cb()
	}
}

func (d *fakeDelivery) acked() int {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.acks
}

// runtimeFixture is a runtime on the emulator's store, and a lease of 1,000
// it granted.
type runtimeFixture struct {
	t       *testing.T
	db      *spanner.Client
	s       *store.Store
	store   *flaky
	records *fakeRecords
	ref     store.LeaseRef
	alerts  []string
	mu      sync.Mutex
}

// fakeRecords is the record topic, which keeps what is published to it;
// failing fails that many publishes.
type fakeRecords struct {
	mu      sync.Mutex
	failing int
	got     []string // authorization/kind
	data    [][]byte
}

type answered struct {
	id  string
	err error
}

func (a answered) Wait(context.Context) (string, error) { return a.id, a.err }

func (r *fakeRecords) Publish(authorization, kind string, data []byte) Waiter {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.failing > 0 {
		r.failing--
		return answered{err: errInjected}
	}
	r.got = append(r.got, authorization+"/"+kind)
	r.data = append(r.data, slices.Clone(data))
	return answered{id: fmt.Sprintf("m%d", len(r.got))}
}

func (r *fakeRecords) published() []string {
	r.mu.Lock()
	defer r.mu.Unlock()
	return slices.Clone(r.got)
}

func newRuntimeFixture(t *testing.T) *runtimeFixture {
	t.Helper()
	if emulator == nil {
		t.Skip(skipped)
	}
	return newRuntimeFixtureOn(t, shared)
}

// newRuntimeFixtureOn is the fixture on a database of its own, for a test
// that reads every lease's rows, as a sweep does.
func newRuntimeFixtureOn(t *testing.T, db *spanner.Client) *runtimeFixture {
	t.Helper()
	s, err := store.New(db, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
		PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
		RequiredTier: 3})
	if err != nil {
		t.Fatal(err)
	}
	f := &runtimeFixture{t: t, db: db, s: s, store: &flaky{Store: s}, records: &fakeRecords{}}
	f.ref = f.grant()
	return f
}

func (f *runtimeFixture) grant() store.LeaseRef {
	f.t.Helper()
	ctx := context.Background()
	ws := storetest.UniqueID("ws")
	if _, err := f.db.Apply(ctx, []*spanner.Mutation{storetest.Enabled(ws), storetest.Member(grantee.Node, grantee.Epoch),
		spanner.InsertMap("tr_credit_balance", map[string]any{
			"workspace_id": ws, "shard": int64(0), "total_credits": int64(100_000), "trust_tier": int64(3)})}); err != nil {
		f.t.Fatal(err)
	}
	id := store.NewLeaseID()
	got, err := f.s.Grant(ctx, store.GrantRequest{Workspace: ws, LeaseID: id, Region: "us-central1", Owner: grantee,
		Amount: 1000, KeyStatusVersion: 7})
	if err != nil || got.Refused != "" {
		f.t.Fatalf("the grant: %+v %v", got, err)
	}
	return store.LeaseRef{Workspace: ws, LeaseID: id}
}

func (f *runtimeFixture) runtime(changes ...func(*Config)) *Runtime {
	f.t.Helper()
	cfg := Config{Store: f.store, Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: time.Minute, MaxLife: 5 * time.Minute, Records: f.records, Wait: time.Second,
		Alert: func(lease, what string) {
			f.mu.Lock()
			defer f.mu.Unlock()
			f.alerts = append(f.alerts, what)
		}}
	for _, change := range changes {
		change(&cfg)
	}
	rt, err := New(cfg)
	if err != nil {
		f.t.Fatal(err)
	}
	return rt
}

func (f *runtimeFixture) alerted() []string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return slices.Clone(f.alerts)
}

// on is a record of the fixture's lease, delivered.
func on(t *testing.T, ref store.LeaseRef, r record.Record) *fakeDelivery {
	t.Helper()
	r.Lease = ref.LeaseID
	data, err := record.Encode(r)
	if err != nil {
		t.Fatalf("the test's record %+v: %v", r, err)
	}
	return &fakeDelivery{lease: ref.LeaseID, data: data, at: start}
}

// round is one round of commits, and the reads again it leads to.
func round(rt *Runtime) {
	rt.commitAll(context.Background())
	rt.workers.Wait()
}

func handleAll(rt *Runtime, ds ...*fakeDelivery) {
	for _, d := range ds {
		rt.handle(context.Background(), d)
	}
}

func acks(ds ...*fakeDelivery) []int {
	out := make([]int, len(ds))
	for i, d := range ds {
		out[i] = d.acked()
	}
	return out
}

func (f *runtimeFixture) loaded() store.Loaded {
	f.t.Helper()
	l, err := f.s.Load(context.Background(), f.ref)
	if err != nil {
		f.t.Fatal(err)
	}
	return l
}

// TestTheRuntimeAcknowledgesWhatACommitMadeDurable: records are applied as
// they come and acknowledged once the commit that books them lands; a
// redelivery is acknowledged with no commit.
func TestTheRuntimeAcknowledgesWhatACommitMadeDurable(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, hb(1, "a", 1, 10)), on(t, f.ref, settle(2, "a", 40, 0)),
		on(t, f.ref, ckpt(3, record.CheckpointOf{Consumed: 40, KeyStatus: 7}))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
		t.Fatalf("acknowledged before the commit: %v", got)
	}
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
		t.Fatalf("acknowledged after the commit: %v", got)
	}
	l := f.loaded()
	if l.Lease.AppliedSeq != 3 || l.Lease.AuditOsum != 40 || l.Lease.Consumed != 40 || l.Lease.CommitVersion != 1 ||
		len(l.Holds) != 0 {
		t.Fatalf("the lease after the commit: %+v", l)
	}
	again := on(t, f.ref, settle(2, "a", 40, 0))
	handleAll(rt, again)
	round(rt)
	if again.acked() != 1 || len(f.store.commitCalls()) != 1 {
		t.Fatalf("a redelivery: acknowledged %d, %d commits", again.acked(), len(f.store.commitCalls()))
	}
}

// TestARefusedCommitAppliesTheRecordsAgain: a member whose commit another
// member's refused reads the lease again and applies its records again;
// what the other committed it skips, and nothing is booked twice.
func TestARefusedCommitAppliesTheRecordsAgain(t *testing.T) {
	f := newRuntimeFixture(t)
	a, b := f.runtime(), f.runtime()
	r1, r2, r3 := settle(1, "a", 40, 0), settle(2, "b", 7, 0), settle(3, "c", 5, 0)
	b1 := on(t, f.ref, r1)
	handleAll(b, b1) // b reads the lease at version 0
	handleAll(a, on(t, f.ref, r1), on(t, f.ref, r2))
	round(a)
	b2, b3 := on(t, f.ref, r2), on(t, f.ref, r3)
	handleAll(b, b2, b3)
	round(b) // refused: read again, 1 and 2 skipped, 3 applied
	if got := acks(b1, b2, b3); !slices.Equal(got, []int{0, 0, 0}) {
		t.Fatalf("acknowledged after a refused commit: %v", got)
	}
	round(b)
	if got := acks(b1, b2, b3); !slices.Equal(got, []int{1, 1, 1}) {
		t.Fatalf("acknowledged after the commit: %v", got)
	}
	if l := f.loaded(); l.Lease.AppliedSeq != 3 || l.Lease.Consumed != 52 || l.Lease.CommitVersion != 2 {
		t.Fatalf("the lease: %+v", l.Lease)
	}
}

// TestACommitWhoseAnswerIsLost: the runtime reads the lease again; the
// commit had landed, so its records are skipped, and acknowledged at the
// next round with nothing booked twice.
func TestACommitWhoseAnswerIsLost(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.lostCommits = 1
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(2, "b", 7, 0))}
	handleAll(rt, ds...)
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{0, 0}) {
		t.Fatalf("acknowledged when the commit's answer was lost: %v", got)
	}
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) || len(f.store.commitCalls()) != 1 {
		t.Fatalf("acknowledged %v after %d commits", got, len(f.store.commitCalls()))
	}
	if l := f.loaded(); l.Lease.AppliedSeq != 2 || l.Lease.Consumed != 47 {
		t.Fatalf("the lease: %+v", l.Lease)
	}
}

// TestAGapStopsTheLease: what came before the gap is committed, then the
// lease is stopped at the gap's record; every record of it is acknowledged,
// those to come too, and a person is told.
func TestAGapStopsTheLease(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) {
		t.Fatalf("acknowledged at the gap: %v", got)
	}
	l := f.loaded()
	if l.Lease.AppliedSeq != 1 || l.Lease.Consumed != 40 || l.Lease.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) {
		t.Fatalf("the lease stopped at the gap: %+v", l.Lease)
	}
	later := on(t, f.ref, settle(4, "d", 1, 0))
	handleAll(rt, later)
	if later.acked() != 1 || !slices.Contains(f.alerted(), "a gap in the lease's records stopped it") {
		t.Fatalf("a record after the gap: acknowledged %d, alerts %v", later.acked(), f.alerted())
	}
}

// TestTheRuntimesFenceTickStoresS: a member that loaded the lease open reads the
// fence when the tick comes, and its commit stores S.
func TestTheRuntimesFenceTickStoresS(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)))
	ctx := context.Background()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil || !row.FenceTime.Valid {
		t.Fatalf("the drained lease: %+v %v", row, err)
	}
	d := on(t, f.ref, tick(1, row.FenceTime.Time.Add(2*time.Second)))
	handleAll(rt, d)
	rt.commitAll(ctx)
	if l := f.loaded(); l.Lease.BoundarySeq != (spanner.NullInt64{Int64: 1, Valid: true}) || d.acked() != 1 {
		t.Fatalf("S after the fence tick: %+v, acknowledged %d", l.Lease, d.acked())
	}
}

// TestAManifestReadsTheWinnersFirst: a member that loaded an open lease
// reads its winners before a manifest lists the holds, and does not put
// back a hold another member's commit decided.
func TestAManifestReadsTheWinnersFirst(t *testing.T) {
	f := newRuntimeFixture(t)
	a := f.runtime()
	handleAll(a, on(t, f.ref, settle(1, "a", 40, 0)))
	round(a)
	held := []record.HeldHold{{Auth: "a", Estimate: 100, Deadline: deadline, Boot: boot},
		{Auth: "b", Estimate: 50, Deadline: deadline, Boot: boot}}
	b := f.runtime()
	handleAll(b, on(t, f.ref, chunkRec(2, held...)), on(t, f.ref, manifestRec(3, digestOf(t, held...), 2)))
	round(b)
	l := f.loaded()
	if len(l.Holds) != 1 || l.Holds[0].AuthorizationID != "b" || !l.Holds[0].Listed ||
		l.Lease.HoldsListedSeq != (spanner.NullInt64{Int64: 3, Valid: true}) || len(l.Chunks) != 0 {
		t.Fatalf("the listing: %+v", l)
	}
}

// TestRecordsOfNoLease are acknowledged as they come, and a person told.
func TestRecordsOfNoLease(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	none := store.LeaseRef{Workspace: "ws", LeaseID: store.NewLeaseID()}
	ds := []*fakeDelivery{on(t, none, settle(1, "a", 40, 0)), on(t, none, settle(2, "b", 7, 0))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) ||
		!slices.Contains(f.alerted(), "a record of a lease the store does not have") {
		t.Fatalf("records of no lease: acknowledged %v, alerts %v", got, f.alerted())
	}
}

// TestARecordNoMemberCanRead is never applied: a person is told, it is
// acknowledged with the commit after it, and an owner record after it is
// a gap.
func TestARecordNoMemberCanRead(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	bad := &fakeDelivery{lease: f.ref.LeaseID, data: []byte(`{"v":1,`), at: start}
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), bad}
	handleAll(rt, ds...)
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) ||
		!slices.Contains(f.alerted(), "a record the auditor cannot read") {
		t.Fatalf("a record no member can read: acknowledged %v, alerts %v", got, f.alerted())
	}
	handleAll(rt, on(t, f.ref, settle(3, "c", 5, 0)))
	if l := f.loaded(); l.Lease.GapSeq != (spanner.NullInt64{Int64: 3, Valid: true}) {
		t.Fatalf("the record after it: %+v", l.Lease)
	}
}

// TestFailedReadsAreTriedAgain: the runtime waits and reads again until the
// store answers.
func TestFailedReadsAreTriedAgain(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.failFind, f.store.failLoad = 2, 2
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	round(rt)
	if l := f.loaded(); l.Lease.AppliedSeq != 1 || d.acked() != 1 {
		t.Fatalf("after failed reads: %+v, acknowledged %d", l.Lease, d.acked())
	}
}

// TestCommitsAreBatched: one commit carries at most MaxBatch leases.
func TestCommitsAreBatched(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime(func(c *Config) { c.MaxBatch = 2 })
	refs := []store.LeaseRef{f.ref, f.grant(), f.grant()}
	for _, ref := range refs {
		handleAll(rt, on(t, ref, settle(1, "a", 40, 0)))
	}
	round(rt)
	calls := f.store.commitCalls()
	if len(calls) != 2 || len(calls[0]) != 2 || len(calls[1]) != 1 {
		t.Fatalf("the commits: %d, of %v", len(calls), calls)
	}
}

// TestABusyLeaseWaitsForTheNextRound: a lease whose handler holds it is
// left to the next round, which commits it.
func TestABusyLeaseWaitsForTheNextRound(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	h := rt.held(f.ref.LeaseID)
	h.mu.Lock()
	round(rt)
	h.mu.Unlock()
	if len(f.store.commitCalls()) != 0 || d.acked() != 0 {
		t.Fatal("a busy lease was committed")
	}
	round(rt)
	if d.acked() != 1 {
		t.Fatal("the next round did not commit it")
	}
}

// fakeSource delivers its records in order, then waits for ctx.
type fakeSource struct{ ds []*fakeDelivery }

func (s fakeSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	for _, d := range s.ds {
		handle(ctx, d)
	}
	<-ctx.Done()
	return nil
}

// TestRunCommitsOnItsOwn: Run commits every CommitEvery, and returns once
// ctx ends.
func TestRunCommitsOnItsOwn(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime(func(c *Config) { c.CommitEvery = 5 * time.Millisecond })
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(2, "b", 7, 0))}
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- rt.Run(ctx, fakeSource{ds}) }()
	deadline := time.Now().Add(10 * time.Second)
	for !slices.Equal(acks(ds...), []int{1, 1}) {
		if time.Now().After(deadline) {
			t.Fatalf("acknowledged %v", acks(ds...))
		}
		time.Sleep(time.Millisecond)
	}
	cancel()
	if err := <-done; err != nil {
		t.Fatal(err)
	}
}

// TestACommitsFaultsAreTold: a person is told of an audit fault, and of a
// charge past the allocation, once the commit that stores it lands.
func TestACommitsFaultsAreTold(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 1500, 0)), on(t, f.ref, ckpt(2, record.CheckpointOf{Consumed: 9,
		KeyStatus: 7})))
	if len(f.alerted()) != 0 {
		t.Fatalf("told before the commit: %v", f.alerted())
	}
	round(rt)
	if got := f.alerted(); !slices.Contains(got, "a charge past the lease's allocation") ||
		!slices.Contains(got, "an audit fault: the owner's checkpoint disagrees with its records") {
		t.Fatalf("the alerts: %v", got)
	}
}

// TestAGapAfterARefusedCommitBooksWhatCameBefore: a member's commit before a
// gap is refused, so it reads the lease again and applies every record it
// kept: those another member committed it skips, and the rest it commits
// before it stops the lease.
func TestAGapAfterARefusedCommitBooksWhatCameBefore(t *testing.T) {
	f := newRuntimeFixture(t)
	a, b := f.runtime(), f.runtime()
	r1, r2, r4 := settle(1, "a", 40, 0), settle(2, "b", 7, 0), settle(4, "d", 1, 0)
	handleAll(a, on(t, f.ref, r1), on(t, f.ref, r2)) // a reads the lease at version 0
	handleAll(b, on(t, f.ref, r1))
	round(b)
	handleAll(a, on(t, f.ref, r4)) // the gap: a's commit is refused, it reads again, and commits 2
	l := f.loaded()
	if l.Lease.AppliedSeq != 2 || l.Lease.Consumed != 47 || l.Lease.GapSeq != (spanner.NullInt64{Int64: 4, Valid: true}) {
		t.Fatalf("the lease stopped at the gap: %+v", l.Lease)
	}
}

// TestALeaseStoppedAtAGapIsDone: a runtime that reads a lease stopped at a
// gap acknowledges its records as they come.
func TestALeaseStoppedAtAGapIsDone(t *testing.T) {
	f := newRuntimeFixture(t)
	handleAll(f.runtime(), on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0)))
	d := on(t, f.ref, settle(4, "d", 1, 0))
	rt := f.runtime()
	handleAll(rt, d)
	if d.acked() != 1 || rt.held(f.ref.LeaseID).lease != nil {
		t.Fatalf("a record of a stopped lease: acknowledged %d", d.acked())
	}
}

// TestAFailedReadAgainHoldsUpOnlyItsLease: a lease whose commit was refused,
// and whose reads then keep failing, leaves the round to commit the other
// leases, and is read again once Spanner answers.
func TestAFailedReadAgainHoldsUpOnlyItsLease(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime(func(c *Config) { c.MaxBatch = 2 })
	other := f.runtime()
	refs := []store.LeaseRef{f.ref, f.grant(), f.grant()}
	a1 := on(t, refs[0], settle(1, "a", 40, 0))
	handleAll(rt, a1) // rt reads lease A at version 0
	handleAll(other, on(t, refs[0], settle(1, "a", 40, 0)))
	round(other) // A at version 1: rt's commit of it will be refused
	a2, b1, c1 := on(t, refs[0], settle(2, "b", 7, 0)), on(t, refs[1], settle(1, "a", 40, 0)), on(t, refs[2], settle(1, "a", 40, 0))
	handleAll(rt, a2, b1, c1)
	f.store.failLoads(refs[0].LeaseID, 1_000_000)
	done := make(chan struct{})
	go func() {
		rt.commitAll(context.Background())
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Fatal("a lease whose reads fail held up the round")
	}
	if got := acks(b1, c1); !slices.Equal(got, []int{1, 1}) {
		t.Fatalf("the other leases' records: acknowledged %v", got)
	}
	f.store.failLoads(refs[0].LeaseID, 0)
	rt.workers.Wait()
	round(rt)
	if got := acks(a1, a2); !slices.Equal(got, []int{1, 1}) {
		t.Fatalf("lease A's records once read again: acknowledged %v", got)
	}
	if l, err := f.s.Load(context.Background(), refs[0]); err != nil || l.Lease.AppliedSeq != 2 || l.Lease.Consumed != 47 {
		t.Fatalf("lease A: %+v %v", l.Lease, err)
	}
}

// TestALostCommitStillTells: a commit that stored a fault, and whose answer
// was lost, is told of when the member reads the lease again.
func TestALostCommitStillTells(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.lostCommits = 1
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 1500, 0)), on(t, f.ref, ckpt(2, record.CheckpointOf{Consumed: 9,
		KeyStatus: 7})))
	round(rt)
	if got := f.alerted(); !slices.Contains(got, "a charge past the lease's allocation") ||
		!slices.Contains(got, "an audit fault: the owner's checkpoint disagrees with its records") {
		t.Fatalf("the alerts after a lost commit: %v", got)
	}
}

// TestALostGapStopStillTells: a stop at a gap whose answer was lost is told
// of when the member reads the lease again, and finds it stopped.
func TestALostGapStopStillTells(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.lostStops = 1
	rt := f.runtime()
	ds := []*fakeDelivery{on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0))}
	handleAll(rt, ds...)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1}) ||
		!slices.Contains(f.alerted(), "a gap in the lease's records stopped it") {
		t.Fatalf("after a lost stop: acknowledged %v, alerts %v", got, f.alerted())
	}
}

// TestADoneLeaseStaysKnown: for ForgetAfter, a lease that is done has its
// later records acknowledged without being read again, and is not told of
// again; then it is forgotten, and read again if a record of it comes.
func TestADoneLeaseStaysKnown(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)), on(t, f.ref, settle(3, "c", 5, 0)))
	round(rt)
	later := on(t, f.ref, settle(4, "d", 1, 0))
	handleAll(rt, later)
	gaps := func() (n int) {
		for _, a := range f.alerted() {
			if a == "a gap in the lease's records stopped it" {
				n++
			}
		}
		return n
	}
	if later.acked() != 1 || gaps() != 1 {
		t.Fatalf("a record of a lease done: acknowledged %d, %d gap alerts", later.acked(), gaps())
	}
	rt.cfg.ForgetAfter = 0
	round(rt)
	handleAll(rt, on(t, f.ref, settle(5, "e", 1, 0)))
	if gaps() != 2 {
		t.Fatalf("a lease forgotten and read again: %d gap alerts", gaps())
	}
}

// TestAClosedLeasesRecordsAreAcknowledged as they come: none is booked.
func TestAClosedLeasesRecordsAreAcknowledged(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	if _, err := shared.Apply(ctx, []*spanner.Mutation{spanner.UpdateMap("tr_lease", map[string]any{
		"workspace_id": f.ref.Workspace, "lease_id": f.ref.LeaseID, "state": "closed",
		"closed_at": time.Now(), "close_kind": "operator"})}); err != nil {
		t.Fatal(err)
	}
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	if l := f.loaded(); d.acked() != 1 || l.Lease.AppliedSeq != 0 {
		t.Fatalf("a record of a closed lease: acknowledged %d, the lease %+v", d.acked(), l.Lease)
	}
}

// TestARecoveryNeverWaitsForTheLease: the round that starts a lease's read
// again returns at once, though a handler holds the lease; the worker reads
// it once the handler lets it go.
func TestARecoveryNeverWaitsForTheLease(t *testing.T) {
	f := newRuntimeFixture(t)
	rt := f.runtime()
	d := on(t, f.ref, settle(1, "a", 40, 0))
	handleAll(rt, d)
	h := rt.held(f.ref.LeaseID)
	h.mu.Lock()
	h.lease, h.recovering = nil, true // as the round leaves a lease whose commit was refused
	started := make(chan struct{})
	go func() {
		rt.recover(context.Background(), h)
		close(started)
	}()
	select {
	case <-started:
	case <-time.After(5 * time.Second):
		t.Fatal("starting a lease's read again waited for the handler that holds it")
	}
	h.mu.Unlock()
	rt.workers.Wait()
	round(rt)
	if d.acked() != 1 {
		t.Fatalf("the lease read again: acknowledged %d", d.acked())
	}
}

// TestADoneLeasesReadTellsItsRow: a member that reads a lease stopped at a
// gap, or closed, tells what its row holds: the gap, an audit fault, a
// charge past the allocation.
func TestADoneLeasesReadTellsItsRow(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	got, _, err := f.s.Commit(ctx, []store.CommitRequest{{Ref: f.ref, AppliedSeq: 2, AuditOsum: 1500,
		Money: []store.MoneyOp{store.Book(1500, 0)}, AuditFault: ptr(int64(2)),
		Winners: []store.Winner{{AuthorizationID: "a", Kind: "settle", Charge: 1500, RecordID: "o1"}}}})
	if err != nil || len(got) != 1 || got[0].Refused != "" {
		t.Fatalf("the commit: %+v %v", got, err)
	}
	if ok, _, err := f.s.StopForGap(ctx, f.ref, got[0].NewVersion, 4); err != nil || !ok {
		t.Fatalf("the stop: %v %v", ok, err)
	}
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(3, "c", 5, 0)))
	alerts := f.alerted()
	for _, want := range []string{"a gap in the lease's records stopped it",
		"an audit fault: the owner's checkpoint disagrees with its records", "a charge past the lease's allocation"} {
		if !slices.Contains(alerts, want) {
			t.Fatalf("the alerts %v, without %q", alerts, want)
		}
	}
}

// leftSource is a source whose Receive returns once ctx ends, though a
// handler it started still runs, as the client library's can after its
// shutdown timeout.
type leftSource struct{ d Delivery }

func (s leftSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	go handle(ctx, s.d)
	<-ctx.Done()
	return nil
}

// TestRunWaitsForItsHandlers: Run returns only once a handler its source
// left running has ended. The handler is held in a read that does not end
// with ctx; Run waits for it past ctx's end, and returns once it ends.
func TestRunWaitsForItsHandlers(t *testing.T) {
	f := newRuntimeFixture(t)
	f.store.finding, f.store.found = make(chan struct{}, 1), make(chan struct{})
	rt := f.runtime()
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- rt.Run(ctx, leftSource{d: on(t, f.ref, settle(1, "a", 40, 0))}) }()
	<-f.store.finding
	cancel()
	select {
	case <-done:
		t.Fatal("Run returned while its handler ran")
	case <-time.After(300 * time.Millisecond):
	}
	close(f.store.found)
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(10 * time.Second):
		t.Fatal("Run did not return once its handler ended")
	}
}

// TestABehindReadTellsWhatTheRowHolds: a member that read the lease open
// and then needs its row, for a tick, tells what another member stored
// there since, and a lease that member stopped at a gap is done; so is one
// the store no longer has, which is told.
func TestABehindReadTellsWhatTheRowHolds(t *testing.T) {
	f := newRuntimeFixture(t)
	a, b := f.runtime(), f.runtime()
	handleAll(a, on(t, f.ref, settle(1, "a", 40, 0)))
	round(a) // a has the lease, open, at version 1
	handleAll(b, on(t, f.ref, settle(2, "b", 1500, 0)), on(t, f.ref, ckpt(3, record.CheckpointOf{Consumed: 9,
		KeyStatus: 7})))
	round(b)
	handleAll(b, on(t, f.ref, settle(5, "d", 1, 0))) // the gap: b stops the lease
	if l := f.loaded().Lease; !l.GapSeq.Valid || !l.AuditFaultSeq.Valid || l.FaultUsage == 0 {
		t.Fatalf("the row b wrote: %+v", l)
	}
	f.mu.Lock()
	f.alerts = nil
	f.mu.Unlock()
	tk := on(t, f.ref, tick(1, start))
	handleAll(a, tk)
	got := f.alerted()
	for _, want := range []string{"a gap in the lease's records stopped it",
		"an audit fault: the owner's checkpoint disagrees with its records", "a charge past the lease's allocation"} {
		if !slices.Contains(got, want) {
			t.Fatalf("a's alerts %v lack %q", got, want)
		}
	}
	if tk.acked() != 1 {
		t.Fatalf("the tick of a lease a found stopped: acknowledged %d", tk.acked())
	}
	later := on(t, f.ref, settle(6, "e", 1, 0))
	handleAll(a, later)
	if later.acked() != 1 {
		t.Fatalf("a later record of the lease a found stopped: acknowledged %d", later.acked())
	}

	f = newRuntimeFixture(t)
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "a", 40, 0)))
	round(rt)
	f.store.mu.Lock()
	f.store.gone = true
	f.store.mu.Unlock()
	tk = on(t, f.ref, tick(1, start))
	handleAll(rt, tk)
	if tk.acked() != 1 || !slices.Contains(f.alerted(), "a record of a lease the store does not have") {
		t.Fatalf("a lease the store no longer has: acknowledged %d, alerts %v", tk.acked(), f.alerted())
	}
}

// TestADrainedLeaseIsBookedReapedAndClosed: once its fence tick has stored
// S, a draining lease's ticks apply its drain log after its owner records,
// reap a hold past its deadline plus the grace at the tick, its full record
// on the record topic first, and close the lease at a tick published after
// the end held; every record is acknowledged.
func TestADrainedLeaseIsBookedReapedAndClosed(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time // the member's, which says when it saw the end
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	ds := []*fakeDelivery{on(t, f.ref, hb(1, "a", 1, 10)), on(t, f.ref, settle(2, "b", 40, 0))}
	handleAll(rt, ds...)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	if got, err := f.s.Append(ctx, store.DrainTerminal{Ref: f.ref, AuthorizationID: "c", RecordID: "dc", Kind: "settle",
		Charge: 5, Estimate: 10, Digest: sum("c"), Money: []byte(`{}`), Cause: "past_cutoff"}); err != nil || got.Refused != "" {
		t.Fatalf("the front door's append: %+v %v", got, err)
	}
	n := int64(0)
	tickAt := func(at time.Time) *fakeDelivery {
		n++
		d := on(t, f.ref, tick(n, at))
		ds = append(ds, d)
		handleAll(rt, d)
		return d
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	round(rt)
	// A microsecond before a's deadline plus the grace: nothing is reaped.
	tickAt(deadline.Add(time.Minute - time.Microsecond))
	if got := f.records.published(); len(got) != 0 {
		t.Fatalf("a reap before its hold was due: %v", got)
	}
	round(rt)
	// Past a's deadline plus the grace, and past the expiry plus MaxLife and
	// the grace, since the lease's holds were never listed.
	late := row.Expiry
	if deadline.After(late) {
		late = deadline
	}
	late = late.Add(time.Hour)
	clock = late
	f.records.mu.Lock()
	f.records.failing = 1
	f.records.mu.Unlock()
	tickAt(late) // a's full record is not published: no reap
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, "a"); err != nil || len(rows) != 0 {
		t.Fatalf("a reap whose full record the topic refused: %+v %v", rows, err)
	}
	tickAt(late) // a reaped
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	// The reap's full record states the hold's basis and, the basis being
	// terms that state none, no boot binding; the pending work then alerts,
	// as the record topic's consumer would see.
	var full reapRecord
	f.records.mu.Lock()
	body := f.records.data[0]
	f.records.mu.Unlock()
	if err := json.Unmarshal(body, &full); err != nil || !bytes.Equal(full.Basis, []byte("terms")) || len(full.Boot) != 0 {
		t.Fatalf("the reap's full record: %+v %v", full, err)
	}
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, "a"); err != nil || len(rows) != 1 || rows[0].RecordID != "reap-a" {
		t.Fatalf("the reap's row: %+v %v", rows, err)
	}
	round(rt)
	tickAt(late.Add(time.Second)) // the reap's row applied: a's winner
	round(rt)
	tickAt(late.Add(3 * time.Second)) // the end seen, at the member's clock: late
	if l := f.loaded(); l.Lease.State != "draining" {
		t.Fatalf("closed at the tick that saw the end: %+v", l.Lease)
	}
	tickAt(late.Add(2*time.Second - time.Microsecond)) // published within the skew allowance of it
	if l := f.loaded(); l.Lease.State != "draining" {
		t.Fatalf("closed at a tick within the skew allowance of the end: %+v", l.Lease)
	}
	tickAt(late.Add(2 * time.Second)) // the close
	l := f.loaded()
	if l.Lease.State != "closed" || l.Lease.Consumed != 55 || l.Lease.AppliedSeq != 2 || len(l.Holds) != 0 {
		t.Fatalf("the closed lease: %+v", l)
	}
	won := map[string]string{}
	for _, p := range l.Packs {
		for _, w := range p.Winners {
			won[w.AuthorizationID] = w.RecordID
		}
	}
	if !reflect.DeepEqual(won, map[string]string{"a": "reap-a", "b": "o2", "c": "dc"}) {
		t.Fatalf("the winners: %v", won)
	}
	for i, d := range ds {
		if d.acked() != 1 {
			t.Fatalf("record %d acknowledged %d times", i, d.acked())
		}
	}
}

// TestARejectedTickReapsNothing: a tick the member cannot apply, one that
// names another lease under this lease's key, drains nothing, though its
// time is past a hold's deadline plus the grace.
func TestARejectedTickReapsNothing(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, hb(1, "a", 1, 10)))
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	handleAll(rt, on(t, f.ref, tick(1, row.FenceTime.Time.Add(2*time.Second)))) // the fence tick: S
	round(rt)
	other := tick(2, deadline.Add(time.Hour))
	other.Lease = "lease-2"
	data, err := record.Encode(other)
	if err != nil {
		t.Fatal(err)
	}
	f.alerts = nil
	handleAll(rt, &fakeDelivery{lease: f.ref.LeaseID, data: data, at: start})
	if got := f.alerted(); !slices.Contains(got, "a record the auditor cannot apply") {
		t.Fatalf("the alerts: %v", got)
	}
	if got := f.records.published(); len(got) != 0 {
		t.Fatalf("a reap at a tick the member rejected: %v", got)
	}
	if rows, _, err := f.s.ReadHoldDrainRows(ctx, f.ref, "a"); err != nil || len(rows) != 0 {
		t.Fatalf("a reap's row at a tick the member rejected: %+v %v", rows, err)
	}
	handleAll(rt, on(t, f.ref, tick(2, deadline.Add(time.Hour))))
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic at the next tick: %v", got)
	}
}

// closing drains the fixture's lease, a settle its one record, to its end:
// the fence tick and S, then a tick at which the member sees the end. It
// returns the delivered ticks and the time a tick closes the lease at.
func closing(t *testing.T, f *runtimeFixture, rt *Runtime, clock *time.Time) ([]*fakeDelivery, time.Time) {
	t.Helper()
	ctx := context.Background()
	handleAll(rt, on(t, f.ref, settle(1, "b", 40, 0)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	late := row.Expiry.Add(time.Hour) // past the expiry plus MaxLife and the grace: no list is needed
	*clock = late
	ds := []*fakeDelivery{on(t, f.ref, tick(1, row.FenceTime.Time.Add(2*time.Second)))} // the fence tick: S
	handleAll(rt, ds[0])
	round(rt)
	ds = append(ds, on(t, f.ref, tick(2, late))) // the end seen
	handleAll(rt, ds[1])
	return ds, late.Add(2 * time.Second)
}

// doneHeld reports whether the runtime holds the lease done, its member
// dropped.
func doneHeld(rt *Runtime, id string) bool {
	rt.mu.Lock()
	h := rt.leases[id]
	rt.mu.Unlock()
	if h == nil {
		return false
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.done && h.lease == nil
}

// TestACloseWhoseAnswerIsLostIsReadAgain: a close that lands but loses its
// answer drops the member; the next round of commits reads the lease
// again, finds it closed, and its member done, with no tick to come.
func TestACloseWhoseAnswerIsLostIsReadAgain(t *testing.T) {
	f := newRuntimeFixture(t)
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	ds, at := closing(t, f, rt, &clock)
	f.store.mu.Lock()
	f.store.lostCloses = 1
	f.store.mu.Unlock()
	d := on(t, f.ref, tick(3, at))
	handleAll(rt, d)
	if l := f.loaded(); l.Lease.State != "closed" {
		t.Fatalf("the close did not land: %+v", l.Lease)
	}
	round(rt)
	if !doneHeld(rt, f.ref.LeaseID) {
		t.Fatal("a lease closed with its answer lost is not done")
	}
	for i, d := range append(ds, d) {
		if d.acked() != 1 {
			t.Fatalf("tick %d acknowledged %d times", i, d.acked())
		}
	}
}

// TestARefusedCloseIsReadAgainWithNoTick: a close refused since another
// member closed the lease first drops the member; the next round of commits
// reads the lease again, with no tick to come, and acknowledges its ticks.
func TestARefusedCloseIsReadAgainWithNoTick(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	ds, at := closing(t, f, rt, &clock)
	l := f.loaded()
	if got, err := f.s.CloseLease(ctx, f.ref, l.Lease.CommitVersion, time.Now(), at); err != nil || got.Refused != "" {
		t.Fatalf("another member's close: %+v %v", got, err)
	}
	d := on(t, f.ref, tick(3, at))
	handleAll(rt, d)
	if d.acked() != 0 {
		t.Fatal("a tick acknowledged at a refused close")
	}
	round(rt)
	if !doneHeld(rt, f.ref.LeaseID) {
		t.Fatal("a lease another member closed is not done")
	}
	for i, d := range append(ds, d) {
		if d.acked() != 1 {
			t.Fatalf("tick %d acknowledged %d times", i, d.acked())
		}
	}
}

// fakeLog is the settle log, which keeps the ticks published to it;
// failing fails that many publishes.
type fakeLog struct {
	mu      sync.Mutex
	failing int
	ticks   map[string][]record.Record
	resumed []string
}

func (l *fakeLog) Publish(lease string, data []byte) Waiter {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.failing > 0 {
		l.failing--
		return answered{err: errInjected}
	}
	r, err := record.Decode(data)
	if err != nil {
		return answered{err: err}
	}
	l.ticks[lease] = append(l.ticks[lease], r)
	return answered{id: "t"}
}

func (l *fakeLog) Resume(lease string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.resumed = append(l.resumed, lease)
}

// TestTheTickerDrainsAndTicks: it marks a lease whose expiry passed
// draining, and publishes a tick carrying its clock's time under each
// draining lease of its region; a lease whose tick failed has its key
// resumed.
func TestTheTickerDrainsAndTicks(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	now := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	log := &fakeLog{ticks: map[string][]record.Record{}}
	tk, err := NewTicker(TickerConfig{Store: f.s, Log: log, Region: "us-central1", Every: time.Hour, Limit: 1000,
		Wait: time.Second, Clock: func() time.Time { return now }})
	if err != nil {
		t.Fatal(err)
	}
	tk.round(ctx)
	if row, _, err := f.s.ReadLease(ctx, f.ref); err != nil || row.State != "draining" || row.DrainedBy.StringVal != "auditor" {
		t.Fatalf("the expired lease: %+v %v", row, err)
	}
	got := log.ticks[f.ref.LeaseID]
	if len(got) != 1 || got[0].Kind != record.Tick || !got[0].TickAt.Equal(now) || got[0].TickNumber != now.UnixMicro() {
		t.Fatalf("the lease's ticks: %+v", got)
	}
	log.failing = 1000
	tk.round(ctx)
	if !slices.Contains(log.resumed, f.ref.LeaseID) {
		t.Fatalf("a failed tick's key was not resumed: %v", log.resumed)
	}
	// A page at a time: every draining lease is ticked, whatever the page.
	other := f.grant()
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, other); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	log.failing, log.ticks = 0, map[string][]record.Record{}
	tk.cfg.Limit = 1
	tk.round(ctx)
	if len(log.ticks[f.ref.LeaseID]) != 1 || len(log.ticks[other.LeaseID]) != 1 {
		t.Fatalf("ticks a page at a time: %d and %d", len(log.ticks[f.ref.LeaseID]), len(log.ticks[other.LeaseID]))
	}
}

// TestAMemberReadAgainReadsTheDrainLogFromItsFirstRow: rows a dropped
// member applied and never committed are applied again by the member read
// in its place, the first for an authorization winning still.
func TestAMemberReadAgainReadsTheDrainLogFromItsFirstRow(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	rt := f.runtime()
	handleAll(rt, on(t, f.ref, settle(1, "b", 40, 0)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	round(rt)
	appendRow := func(id string, charge int64) {
		t.Helper()
		if got, err := f.s.Append(ctx, store.DrainTerminal{Ref: f.ref, AuthorizationID: "a", RecordID: id,
			Kind: "settle", Charge: charge, Estimate: 10, Digest: sum(id), Money: []byte(`{}`),
			Cause: "past_cutoff"}); err != nil || got.Refused != "" {
			t.Fatalf("the append of %s: %+v %v", id, got, err)
		}
	}
	appendRow("d7", 7)
	tickAt(row.FenceTime.Time.Add(3 * time.Second)) // d7 applied
	f.store.mu.Lock()
	f.store.failCommit = 1
	f.store.mu.Unlock()
	round(rt) // the commit fails: the member is read again
	appendRow("d11", 11)
	tickAt(row.FenceTime.Time.Add(4 * time.Second))
	round(rt)
	won := map[string]store.Winner{}
	for _, p := range f.loaded().Packs {
		for _, w := range p.Winners {
			won[w.AuthorizationID] = w
		}
	}
	if w := won["a"]; w.RecordID != "d7" || w.Charge != 7 {
		t.Fatalf("a's winner: %+v", w)
	}
}

// TestAnUnlistedLeaseClosesOnlyOnceItsHoldsCouldHaveEnded: a lease whose
// holds no list named ends no sooner than its expiry plus their maximum
// life plus the grace, and closes at a tick published the skew allowance
// after the member saw that.
func TestAnUnlistedLeaseClosesOnlyOnceItsHoldsCouldHaveEnded(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	handleAll(rt, on(t, f.ref, settle(1, "b", 40, 0)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		clock = at
		handleAll(rt, on(t, f.ref, tick(n, at)))
		round(rt)
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second)) // the fence tick: S
	end := row.Expiry.Add(5*time.Minute + time.Minute)
	for _, at := range []time.Time{end.Add(-time.Minute), end, end.Add(2*time.Second - time.Microsecond)} {
		tickAt(at)
		if l := f.loaded(); l.Lease.State != "draining" {
			t.Fatalf("closed at %v, its holds' end %v: %+v", at, end, l.Lease)
		}
	}
	tickAt(end.Add(2 * time.Second))
	if l := f.loaded(); l.Lease.State != "closed" {
		t.Fatalf("not closed the skew allowance after its holds' end: %+v", l.Lease)
	}
}

// TestADrainStillGoingPastEveryHoldsTimeIsTold: a lease still draining once
// its expiry plus a hold's longest life, the grace and the allowance has
// passed, as one whose reaps the record topic keeps refusing, is told of
// once, at the first tick past that, and not before; with no allowance,
// never.
func TestADrainStillGoingPastEveryHoldsTimeIsTold(t *testing.T) {
	for _, allowance := range []time.Duration{10 * time.Minute, 0} {
		f := newRuntimeFixture(t)
		ctx := context.Background()
		rt := f.runtime(func(c *Config) { c.DrainOverdue = allowance })
		handleAll(rt, on(t, f.ref, hb(1, "a", 1, 10)))
		if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
			t.Fatalf("the draining write: %v %v", ok, err)
		}
		row, _, err := f.s.ReadLease(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		f.records.mu.Lock()
		f.records.failing = 1 << 20 // every reap's full record refused: the drain never ends
		f.records.mu.Unlock()
		n := int64(0)
		tickAt := func(at time.Time) {
			n++
			handleAll(rt, on(t, f.ref, tick(n, at)))
			round(rt)
		}
		told := func() int {
			c := 0
			for _, a := range f.alerted() {
				if a == AlertDrainOverdue {
					c++
				}
			}
			return c
		}
		tickAt(row.FenceTime.Time.Add(2 * time.Second))                     // the fence tick: S
		due := row.Expiry.Add(5*time.Minute + time.Minute + 10*time.Minute) // MaxLife, the grace, the allowance
		tickAt(due.Add(-time.Microsecond))
		if told() != 0 {
			t.Fatalf("allowance %v: told before the drain was overdue", allowance)
		}
		want := 1
		if allowance == 0 {
			want = 0
		}
		tickAt(due)
		if got := told(); got != want {
			t.Fatalf("allowance %v: told %d times at the bound", allowance, got)
		}
		tickAt(due.Add(time.Hour))
		if got := told(); got != want {
			t.Fatalf("allowance %v: told %d times after", allowance, got)
		}
		if l := f.loaded(); l.Lease.State != "draining" {
			t.Fatalf("the lease: %+v", l.Lease)
		}
	}
}

// TestADrainOverdueIsToldThoughItsBoundaryIsNotStored: a draining lease
// whose boundary commit keeps failing, so its drain cannot move, is told
// of once past the bound all the same.
func TestADrainOverdueIsToldThoughItsBoundaryIsNotStored(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	rt := f.runtime(func(c *Config) { c.DrainOverdue = 10 * time.Minute })
	handleAll(rt, on(t, f.ref, hb(1, "a", 1, 10)))
	round(rt)
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	f.store.mu.Lock()
	f.store.failCommit = 1 << 20 // every commit, the boundary's included, fails
	f.store.mu.Unlock()
	n := int64(1)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
		round(rt)
	}
	told := func() int {
		c := 0
		for _, a := range f.alerted() {
			if a == AlertDrainOverdue {
				c++
			}
		}
		return c
	}
	due := row.Expiry.Add(5*time.Minute + time.Minute + 10*time.Minute)
	tickAt(due.Add(-time.Microsecond))
	if told() != 0 {
		t.Fatal("told before the bound")
	}
	tickAt(due)
	if told() != 1 {
		t.Fatalf("told %d times at the bound", told())
	}
	tickAt(due.Add(time.Minute))
	if told() != 1 {
		t.Fatalf("told %d times after", told())
	}
	if l, _, err := f.s.ReadLease(ctx, f.ref); err != nil || l.BoundarySeq.Valid {
		t.Fatalf("the boundary was stored, so the commits did not fail: %+v %v", l, err)
	}
}

// TestAReapStatesTheBootBindingTheOwnerStated: a hold whose first
// heartbeat record states the authorization's boot binding is reaped with
// a full record that states it, which the pending work reads, so the
// reap's work can be done.
func TestAReapStatesTheBootBindingTheOwnerStated(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	first := hb(1, "a", 1, 10)
	first.Boot = []byte("boot-1")
	handleAll(rt, on(t, f.ref, first), on(t, f.ref, settle(2, "b", 40, 0)))
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second))
	round(rt)
	if l := f.loaded(); len(l.Holds) != 1 || !bytes.Equal(l.Holds[0].Boot, []byte("boot-1")) {
		t.Fatalf("the hold's row: %+v", l.Holds)
	}
	late := row.Expiry
	if deadline.After(late) {
		late = deadline
	}
	late = late.Add(time.Hour)
	clock = late
	tickAt(late)
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	var full reapRecord
	f.records.mu.Lock()
	body := f.records.data[0]
	f.records.mu.Unlock()
	if err := json.Unmarshal(body, &full); err != nil || !bytes.Equal(full.Boot, []byte("boot-1")) ||
		!bytes.Equal(bootOf(body), []byte("boot-1")) {
		t.Fatalf("the reap's full record: %+v %v", full, err)
	}
}

// TestAReapReadsNoBootBindingFromABasis: a hold whose first heartbeat
// record states no boot binding, as an owner before the record carried one
// published it, is reaped with a full record whose boot binding is empty,
// whatever its basis, the gateway's, contains: the basis is nobody's
// statement of the authorization's boot.
func TestAReapReadsNoBootBindingFromABasis(t *testing.T) {
	f := newRuntimeFixture(t)
	ctx := context.Background()
	var clock time.Time
	rt := f.runtime(func(c *Config) { c.Clock = func() time.Time { return clock } })
	first := hb(1, "a", 1, 10)
	first.Basis = []byte(`{"boot":"Ym9vdC0y","model":"m"}`)
	handleAll(rt, on(t, f.ref, first), on(t, f.ref, settle(2, "b", 40, 0)))
	if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
		t.Fatalf("the draining write: %v %v", ok, err)
	}
	row, _, err := f.s.ReadLease(ctx, f.ref)
	if err != nil {
		t.Fatal(err)
	}
	n := int64(0)
	tickAt := func(at time.Time) {
		n++
		handleAll(rt, on(t, f.ref, tick(n, at)))
	}
	tickAt(row.FenceTime.Time.Add(2 * time.Second))
	round(rt)
	if l := f.loaded(); len(l.Holds) != 1 || len(l.Holds[0].Boot) != 0 {
		t.Fatalf("the hold's row: %+v", l.Holds)
	}
	late := row.Expiry
	if deadline.After(late) {
		late = deadline
	}
	late = late.Add(time.Hour)
	clock = late
	tickAt(late)
	if got := f.records.published(); !slices.Equal(got, []string{"a/record"}) {
		t.Fatalf("the record topic: %v", got)
	}
	var full reapRecord
	f.records.mu.Lock()
	body := f.records.data[0]
	f.records.mu.Unlock()
	if err := json.Unmarshal(body, &full); err != nil || len(full.Boot) != 0 || !bytes.Equal(full.Basis, first.Basis) ||
		len(bootOf(body)) != 0 {
		t.Fatalf("the reap's full record: %+v %v", full, err)
	}
}

func failLeaseLoadInterceptor(fail *atomic.Bool) grpc.StreamClientInterceptor {
	return func(ctx context.Context, desc *grpc.StreamDesc, cc *grpc.ClientConn, method string,
		streamer grpc.Streamer, opts ...grpc.CallOption) (grpc.ClientStream, error) {
		if !fail.Load() || method != spannerpb.Spanner_StreamingRead_FullMethodName {
			return streamer(ctx, desc, cc, method, opts...)
		}
		return &failLoadStream{
			ctx:  ctx,
			fail: fail,
			open: func() (grpc.ClientStream, error) {
				return streamer(ctx, desc, cc, method, opts...)
			},
		}, nil
	}
}

type failLoadStream struct {
	ctx  context.Context
	fail *atomic.Bool
	open func() (grpc.ClientStream, error)

	mu  sync.Mutex
	st  grpc.ClientStream
	err error
}

func (s *failLoadStream) Header() (metadata.MD, error) {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil || st == nil {
		return nil, nil
	}
	return st.Header()
}

func (s *failLoadStream) Trailer() metadata.MD {
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		return nil
	}
	return st.Trailer()
}

func (s *failLoadStream) CloseSend() error {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil || st == nil {
		return nil
	}
	return st.CloseSend()
}

func (s *failLoadStream) Context() context.Context {
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		return s.ctx
	}
	return st.Context()
}

func (s *failLoadStream) SendMsg(m any) error {
	if s.fail.Load() {
		if req, ok := m.(*spannerpb.ReadRequest); ok && req.GetTable() == "tr_lease" &&
			req.GetRequestOptions().GetRequestTag() == "fastpath-load" {
			s.mu.Lock()
			s.err = status.Error(codes.NotFound, "Table not found: tr_lease (injected)")
			s.mu.Unlock()
			return nil
		}
	}
	s.mu.Lock()
	st := s.st
	s.mu.Unlock()
	if st == nil {
		var err error
		st, err = s.open()
		if err != nil {
			return err
		}
		s.mu.Lock()
		s.st = st
		s.mu.Unlock()
	}
	return st.SendMsg(m)
}

func (s *failLoadStream) RecvMsg(m any) error {
	s.mu.Lock()
	st, err := s.st, s.err
	s.mu.Unlock()
	if err != nil {
		return err
	}
	if st == nil {
		return io.EOF
	}
	return st.RecvMsg(m)
}

// TestRecoveryLoadNonRowNotFound checks that after a commit fails without
// committing, a non-row NotFound from Store.Load during recovery retains
// pending deliveries unacknowledged until a later load succeeds and the next
// commit acknowledges them in order, while a genuinely absent lease row still
// finishes and acknowledges them.
func TestRecoveryLoadNonRowNotFound(t *testing.T) {
	t.Run("non-row NotFound retains deliveries", func(t *testing.T) {
		if emulator == nil {
			t.Skip(skipped)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		var failLoad atomic.Bool
		client, err := emulator.Client(ctx, "spike",
			option.WithGRPCDialOption(grpc.WithChainStreamInterceptor(failLeaseLoadInterceptor(&failLoad))))
		if err != nil {
			cancel()
			t.Fatal(err)
		}
		t.Cleanup(client.Close)
		f := newRuntimeFixtureOn(t, client)
		var loadMu sync.Mutex
		var loadErrs []error
		loadFailed := make(chan struct{}, 16)
		f.store.onLoad = func(err error) {
			if err == nil {
				return
			}
			loadMu.Lock()
			loadErrs = append(loadErrs, err)
			loadMu.Unlock()
			select {
			case loadFailed <- struct{}{}:
			default:
			}
		}
		rt := f.runtime()
		defer rt.workers.Wait()
		defer cancel()
		defer failLoad.Store(false)

		var ackMu sync.Mutex
		var ackOrder []int
		track := func(seq int, d *fakeDelivery) *fakeDelivery {
			d.onAck = func() {
				ackMu.Lock()
				ackOrder = append(ackOrder, seq)
				ackMu.Unlock()
			}
			return d
		}
		ds := []*fakeDelivery{
			track(1, on(t, f.ref, settle(1, "a", 40, 0))),
			track(2, on(t, f.ref, settle(2, "b", 7, 0))),
			track(3, on(t, f.ref, settle(3, "c", 5, 0))),
		}
		for _, d := range ds {
			rt.handle(ctx, d)
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
			t.Fatalf("acknowledged before commit: %v", got)
		}
		f.store.failCommit = 1
		failLoad.Store(true)
		rt.commitAll(ctx)
		for i := range 3 {
			select {
			case <-loadFailed:
			case <-ctx.Done():
				t.Fatalf("timed out waiting for failed recovery load %d: %v", i+1, ctx.Err())
			}
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
			t.Fatalf("acknowledged while recovery load saw non-row NotFound: %v", got)
		}
		if alerts := f.alerted(); len(alerts) != 0 {
			t.Fatalf("unexpected alerts while recovery load saw non-row NotFound: %v", alerts)
		}
		loadMu.Lock()
		seenErrs := slices.Clone(loadErrs)
		loadMu.Unlock()
		for _, err := range seenErrs {
			if spanner.ErrCode(err) != codes.NotFound || errors.Is(err, store.ErrNoLease) || errors.Is(err, spanner.ErrRowNotFound) {
				t.Fatalf("recovery load error = %v (code %v), want non-row codes.NotFound", err, spanner.ErrCode(err))
			}
		}
		checkStore, err := store.New(shared, store.Config{LiveFor: time.Hour, Window: 30 * time.Second, Skew: 2 * time.Second,
			PublishDeadline: 5 * time.Second, MaxLife: 5 * time.Minute, Grace: time.Minute, Allowance: 1_000_000,
			RequiredTier: 3})
		if err != nil {
			t.Fatal(err)
		}
		if before, err := checkStore.Load(ctx, f.ref); err != nil || before.Lease.AppliedSeq != 0 ||
			before.Lease.Consumed != 0 || before.Lease.CommitVersion != 0 {
			t.Fatalf("lease changed despite failed commit: %+v %v", before.Lease, err)
		}

		failLoad.Store(false)
		rt.workers.Wait()
		h := rt.held(f.ref.LeaseID)
		h.mu.Lock()
		pending, done, hasLease := len(h.pending), h.done, h.lease != nil
		h.mu.Unlock()
		if pending != 3 || done || !hasLease {
			t.Fatalf("after recovery load: pending=%d done=%v hasLease=%v, want 3 false true", pending, done, hasLease)
		}
		if got := acks(ds...); !slices.Equal(got, []int{0, 0, 0}) {
			t.Fatalf("acknowledged before the replayed commit landed: %v", got)
		}
		rt.commitAll(ctx)
		rt.workers.Wait()
		if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
			t.Fatalf("acknowledged after recovery commit: %v", got)
		}
		ackMu.Lock()
		gotOrder := slices.Clone(ackOrder)
		ackMu.Unlock()
		if !slices.Equal(gotOrder, []int{1, 2, 3}) {
			t.Fatalf("acknowledgement order = %v, want [1 2 3]", gotOrder)
		}
		if after := f.loaded().Lease; after.AppliedSeq != 3 || after.Consumed != 52 || after.CommitVersion != 1 {
			t.Fatalf("lease after recovery commit: %+v", after)
		}
	})

	t.Run("absent lease still finishes", func(t *testing.T) {
		f := newRuntimeFixture(t)
		ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		rt := f.runtime()
		defer rt.workers.Wait()
		defer cancel()

		ds := []*fakeDelivery{
			on(t, f.ref, settle(1, "a", 40, 0)),
			on(t, f.ref, settle(2, "b", 7, 0)),
			on(t, f.ref, settle(3, "c", 5, 0)),
		}
		for _, d := range ds {
			rt.handle(ctx, d)
		}
		if _, err := shared.ReadWriteTransaction(ctx, func(ctx context.Context, txn *spanner.ReadWriteTransaction) error {
			_, err := txn.Update(ctx, spanner.Statement{
				SQL:    `DELETE FROM tr_lease WHERE workspace_id = @w AND lease_id = @l`,
				Params: map[string]any{"w": f.ref.Workspace, "l": f.ref.LeaseID},
			})
			return err
		}); err != nil {
			t.Fatal(err)
		}
		f.store.failCommit = 1
		rt.commitAll(ctx)
		rt.workers.Wait()
		if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
			t.Fatalf("acknowledged for genuinely absent lease: %v, want [1 1 1]", got)
		}
		if alerts := f.alerted(); !slices.Contains(alerts, AlertNoSuchLease) {
			t.Fatalf("alerts = %v, want %q", alerts, AlertNoSuchLease)
		}
		h := rt.held(f.ref.LeaseID)
		h.mu.Lock()
		done, pending := h.done, len(h.pending)
		h.mu.Unlock()
		if !done || pending != 0 {
			t.Fatalf("held lease state: done=%v pending=%d, want true 0", done, pending)
		}
	})
}

type memLease struct {
	lease  store.Lease
	holds  map[string]store.HoldRow
	chunks map[int64]store.Chunk
	packs  []store.Pack
	drain  []store.DrainRow
}

type memStore struct {
	mu               sync.Mutex
	leases           map[store.LeaseRef]*memLease
	byID             map[string]store.LeaseRef
	now              func() time.Time
	commitCalls      [][]store.CommitRequest
	loadCalls        int
	readDrainCalls   int
	stopForGapCalls  int
	loadWinnersCalls int
	onCommit         func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool)
	onStopForGap     func(ctx context.Context, ref store.LeaseRef, ver, seq int64) (bool, time.Time, error, bool)
	onReadDrain      func(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error, bool)
}

func newMemStore() *memStore {
	return &memStore{
		leases: map[store.LeaseRef]*memLease{},
		byID:   map[string]store.LeaseRef{},
		now:    func() time.Time { return start.Add(time.Second) },
	}
}

func (m *memStore) addLease(l store.Lease) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if l.Expiry.IsZero() {
		l.Expiry = start.Add(time.Hour)
	}
	m.leases[l.Ref] = &memLease{
		lease:  l,
		holds:  map[string]store.HoldRow{},
		chunks: map[int64]store.Chunk{},
	}
	m.byID[l.Ref.LeaseID] = l.Ref
}

func (m *memStore) addDrain(ref store.LeaseRef, rows ...store.DrainRow) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ml := m.leases[ref]
	for _, r := range rows {
		if r.CommitTS.IsZero() {
			r.CommitTS = m.now().Add(time.Duration(len(ml.drain)+1) * time.Millisecond)
		}
		ml.drain = append(ml.drain, r)
	}
}

func (m *memStore) getCommits() [][]store.CommitRequest {
	m.mu.Lock()
	defer m.mu.Unlock()
	return slices.Clone(m.commitCalls)
}

func (m *memStore) getLoadCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.loadCalls
}

func (m *memStore) getReadDrainCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.readDrainCalls
}

func (m *memStore) getStopForGapCalls() int {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.stopForGapCalls
}

func (m *memStore) FindLease(_ context.Context, leaseID string) (store.LeaseRef, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ref, ok := m.byID[leaseID]
	if !ok {
		return store.LeaseRef{}, store.ErrNoLease
	}
	return ref, nil
}

func (m *memStore) Load(_ context.Context, ref store.LeaseRef) (store.Loaded, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.loadCalls++
	ml, ok := m.leases[ref]
	if !ok {
		return store.Loaded{}, store.ErrNoLease
	}
	out := store.Loaded{Lease: ml.lease}
	for _, h := range ml.holds {
		out.Holds = append(out.Holds, h)
	}
	for _, c := range ml.chunks {
		out.Chunks = append(out.Chunks, c)
	}
	if ml.lease.State == "draining" {
		out.Packs = slices.Clone(ml.packs)
	}
	return out, nil
}

func (m *memStore) ReadLease(_ context.Context, ref store.LeaseRef) (store.Lease, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok {
		return store.Lease{}, time.Time{}, store.ErrNoLease
	}
	return ml.lease, m.now(), nil
}

func (m *memStore) LoadWinners(_ context.Context, ref store.LeaseRef) ([]store.Pack, time.Time, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.loadWinnersCalls++
	ml, ok := m.leases[ref]
	if !ok {
		return nil, time.Time{}, store.ErrNoLease
	}
	return slices.Clone(ml.packs), m.now(), nil
}

func (m *memStore) applyCommitLocked(reqs []store.CommitRequest) ([]store.CommitResult, time.Time) {
	ts := m.now().UTC()
	out := make([]store.CommitResult, len(reqs))
	for i, r := range reqs {
		res := store.CommitResult{Ref: r.Ref}
		ml, ok := m.leases[r.Ref]
		if !ok {
			res.Refused = store.RefusedClosed
			out[i] = res
			continue
		}
		switch {
		case ml.lease.CommitVersion != r.ReadVersion:
			res.Refused = store.RefusedVersion
		case ml.lease.State == "closed":
			res.Refused = store.RefusedClosed
		case ml.lease.GapSeq.Valid:
			res.Refused = store.RefusedGap
		case ml.lease.BoundarySeq.Valid && ml.lease.BoundarySeq.Int64 != r.AppliedSeq:
			res.Refused = store.RefusedBoundary
		}
		if res.Refused != "" {
			out[i] = res
			continue
		}
		ml.lease.CommitVersion++
		ml.lease.AppliedSeq = r.AppliedSeq
		ml.lease.LastTick = r.LastTick
		ml.lease.AuditOsum = r.AuditOsum
		if r.Boundary != nil && !ml.lease.BoundarySeq.Valid {
			ml.lease.BoundarySeq = spanner.NullInt64{Int64: r.Boundary.S, Valid: true}
			ml.lease.BoundaryPublishTime = spanner.NullTime{Time: r.Boundary.T, Valid: true}
		}
		if r.HoldsListedSeq != nil {
			ml.lease.HoldsListedSeq = spanner.NullInt64{Int64: *r.HoldsListedSeq, Valid: true}
		}
		if r.AuditFault != nil && !ml.lease.AuditFaultSeq.Valid {
			ml.lease.AuditFaultSeq = spanner.NullInt64{Int64: *r.AuditFault, Valid: true}
			ml.lease.Revoked = true
			res.AuditFault = r.AuditFault
		}
		for _, op := range r.Money {
			if op.Book && !op.Check {
				ml.lease.Consumed += op.Charge
				if op.ShortfallTotal > ml.lease.ShortfallTotal {
					ml.lease.Allocation += op.ShortfallTotal - ml.lease.ShortfallTotal
					ml.lease.ShortfallTotal = op.ShortfallTotal
				}
			} else if op.Amount > 0 && op.Amount <= ml.lease.Allocation-ml.lease.Consumed {
				ml.lease.Allocation -= op.Amount
				ml.lease.Returned += op.Amount
			}
		}
		for _, h := range r.PutHolds {
			ml.holds[h.AuthorizationID] = h
		}
		for _, w := range r.Winners {
			delete(ml.holds, w.AuthorizationID)
		}
		if r.DropChunks {
			ml.chunks = map[int64]store.Chunk{}
		}
		for _, c := range r.PutChunks {
			ml.chunks[c.Seq] = c
		}
		ml.packs = append(ml.packs, store.Pack{CommitVersion: ml.lease.CommitVersion, Winners: slices.Clone(r.Winners)})
		res.NewVersion = ml.lease.CommitVersion
		res.State = ml.lease.State
		out[i] = res
	}
	return out, ts
}

func (m *memStore) Commit(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
	m.mu.Lock()
	m.commitCalls = append(m.commitCalls, slices.Clone(reqs))
	hook := m.onCommit
	m.mu.Unlock()
	if hook != nil {
		if res, ts, err, handled := hook(ctx, reqs); handled {
			return res, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	res, ts := m.applyCommitLocked(reqs)
	return res, ts, nil
}

func (m *memStore) StopForGap(ctx context.Context, ref store.LeaseRef, ver, seq int64) (bool, time.Time, error) {
	m.mu.Lock()
	m.stopForGapCalls++
	hook := m.onStopForGap
	m.mu.Unlock()
	if hook != nil {
		if ok, ts, err, handled := hook(ctx, ref, ver, seq); handled {
			return ok, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok || ml.lease.CommitVersion != ver || ml.lease.GapSeq.Valid {
		return false, m.now(), nil
	}
	ml.lease.GapSeq = spanner.NullInt64{Int64: seq, Valid: true}
	return true, m.now(), nil
}

func (m *memStore) ReadDrainSince(ctx context.Context, ref store.LeaseRef, cursor time.Time) ([]store.DrainRow, time.Time, error) {
	m.mu.Lock()
	m.readDrainCalls++
	hook := m.onReadDrain
	m.mu.Unlock()
	if hook != nil {
		if rows, ts, err, handled := hook(ctx, ref, cursor); handled {
			return rows, ts, err
		}
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	ml, ok := m.leases[ref]
	if !ok {
		return nil, time.Time{}, store.ErrNoLease
	}
	var out []store.DrainRow
	read := cursor
	for _, r := range ml.drain {
		if r.CommitTS.After(cursor) {
			out = append(out, r)
		}
		if r.CommitTS.After(read) {
			read = r.CommitTS
		}
	}
	slices.SortFunc(out, func(a, b store.DrainRow) int {
		if c := a.CommitTS.Compare(b.CommitTS); c != 0 {
			return c
		}
		return strings.Compare(a.RecordID, b.RecordID)
	})
	if read.IsZero() {
		read = m.now()
	}
	return out, read, nil
}

func (m *memStore) Reap(context.Context, store.LeaseRef, int64, time.Time, store.ReapRow) (store.Refusal, time.Time, error) {
	return "", m.now(), nil
}
func (m *memStore) CloseLease(context.Context, store.LeaseRef, int64, time.Time, time.Time) (store.CloseResult, error) {
	return store.CloseResult{Refused: store.RefusedTooSoon}, nil
}
func (m *memStore) ScanUnretired(context.Context, store.LeaseRef, int) ([]store.LeaseRef, error) {
	return nil, nil
}
func (m *memStore) RetireLease(context.Context, store.LeaseRef) (store.RetireResult, error) {
	return store.RetireResult{}, nil
}

type lapsingDelivery struct {
	msgID    string
	lease    string
	data     []byte
	at       time.Time
	lapsed   atomic.Bool
	acked    atomic.Int64
	lateAcks atomic.Int64
	onAck    func()
}

func (d *lapsingDelivery) Lease() string        { return d.lease }
func (d *lapsingDelivery) Data() []byte         { return d.data }
func (d *lapsingDelivery) Published() time.Time { return d.at }
func (d *lapsingDelivery) Ack() {
	if d.lapsed.Load() {
		d.lateAcks.Add(1)
		return
	}
	d.acked.Add(1)
	if d.onAck != nil {
		d.onAck()
	}
}

type redeliveringSource struct {
	mu        sync.Mutex
	msgs      map[string][]*lapsingDelivery
	ch        chan *lapsingDelivery
	closed    bool
	closeCh   chan struct{}
	onHandled func(*lapsingDelivery)
}

func newRedeliveringSource() *redeliveringSource {
	return &redeliveringSource{
		msgs:    map[string][]*lapsingDelivery{},
		ch:      make(chan *lapsingDelivery, 256),
		closeCh: make(chan struct{}),
	}
}

func (s *redeliveringSource) send(msgID, lease string, data []byte, at time.Time) *lapsingDelivery {
	d := &lapsingDelivery{msgID: msgID, lease: lease, data: data, at: at}
	s.mu.Lock()
	s.msgs[msgID] = append(s.msgs[msgID], d)
	closed := s.closed
	s.mu.Unlock()
	if !closed {
		s.ch <- d
	}
	return d
}

func (s *redeliveringSource) lapse(msgID string) *lapsingDelivery {
	s.mu.Lock()
	list := s.msgs[msgID]
	last := list[len(list)-1]
	last.lapsed.Store(true)
	next := &lapsingDelivery{msgID: last.msgID, lease: last.lease, data: last.data, at: last.at}
	s.msgs[msgID] = append(list, next)
	closed := s.closed
	s.mu.Unlock()
	if !closed {
		s.ch <- next
	}
	return next
}

func (s *redeliveringSource) stop() {
	s.mu.Lock()
	if !s.closed {
		s.closed = true
		close(s.closeCh)
	}
	s.mu.Unlock()
}

func (s *redeliveringSource) Receive(ctx context.Context, handle func(context.Context, Delivery)) error {
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-s.closeCh:
			return nil
		case d := <-s.ch:
			handle(ctx, d)
			if s.onHandled != nil {
				s.onHandled(d)
			}
		}
	}
}

func TestRuntimeConfigBudgetBounds(t *testing.T) {
	base := func() Config {
		return Config{
			Store: &blocking{}, CommitEvery: time.Hour, MaxBatch: 1, Retry: time.Millisecond,
			MaxLife: time.Minute, Records: &fakeRecords{}, Wait: time.Second,
		}
	}
	rt, err := New(base())
	if err != nil {
		t.Fatal(err)
	}
	if rt.cfg.maxPackBytes != store.MaxPackBytes || rt.cfg.maxPackCellBytes != store.MaxPackCellBytes ||
		rt.cfg.maxCommitBytes != store.MaxCommitBytes || rt.cfg.maxCommitMutations != store.MaxCommitMutations {
		t.Fatalf("defaults mismatch: %+v", rt.cfg)
	}
	bads := []func(*Config){
		func(c *Config) { c.maxPackBytes = -1 },
		func(c *Config) { c.maxPackBytes = store.MaxPackBytes + 1 },
		func(c *Config) { c.maxPackCellBytes = -1 },
		func(c *Config) { c.maxPackCellBytes = store.MaxPackCellBytes + 1 },
		func(c *Config) { c.maxPackCellBytes = 500 }, // default maxPackBytes (4 MiB) > 500
		func(c *Config) { c.maxPackBytes = 600; c.maxPackCellBytes = 500 },
		func(c *Config) { c.maxCommitBytes = -1 },
		func(c *Config) { c.maxCommitBytes = store.MaxCommitBytes + 1 },
		func(c *Config) { c.maxCommitMutations = -1 },
		func(c *Config) { c.maxCommitMutations = store.MaxCommitMutations + 1 },
	}
	for i, fn := range bads {
		cfg := base()
		fn(&cfg)
		if _, err := New(cfg); err == nil {
			t.Errorf("case %d: expected New error", i)
		}
	}
}

func TestUnderestimateAlertsShapesAndTallyLine(t *testing.T) {
	db, s := newFakeAuditorStore(t)
	ts := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
	r := store.LeaseRef{Workspace: "ws-secret-1", LeaseID: "lease-u1"}
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)

	var nextStats *spannerpb.CommitResponse_CommitStats
	var dropSink, dupSink bool
	corruptIdx := -1
	var wrapCalls int
	db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
		return &spannerpb.CommitResponse{
			CommitTimestamp: timestamppb.New(ts),
			CommitStats:     nextStats,
		}, nil
	}
	wrap := &funcStore{
		Store: s,
		commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
			wrapCalls++
			if dropSink {
				ctx = store.WithCommitStatSink(ctx, nil)
			}
			res, cts, err := s.Commit(ctx, reqs)
			if dupSink && err == nil {
				_, _, _ = s.Commit(ctx, reqs)
			}
			if corruptIdx >= 0 && err == nil && corruptIdx < len(res) {
				res[corruptIdx].State = "bogus"
			}
			return res, cts, err
		},
	}

	runOne := func(t *testing.T, rt *Runtime, recs ...record.Record) {
		t.Helper()
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs...)
		accountPending(rt, h)
		rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
	}

	// (1) Nil CommitStats -> no underestimate alert, stats_nil == 1, est_bytes/est_mut recorded.
	clock := &fakeClock{t: ts}
	rt, alerts, alertsMu := newOfflineRuntime(t, wrap, clock)
	rt.InitTally(ts.Add(-10 * time.Second))
	nextStats = nil
	runOne(t, rt, refund(1, "a1"))
	tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 50, false)
	if tl.StatsNil != 1 || tl.StatsCallbacks != 1 || tl.Underestimates != 0 || tl.EstBytesSum <= 0 || tl.EstMutSum <= 0 || tl.Successes != 1 {
		t.Fatalf("nil stats tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alert on nil stats: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (2) Missing callback -> no alert, stats_missing_callbacks == 1, stats_nil == 0.
	ts = ts.Add(time.Minute)
	dropSink = true
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: 999999}
	runOne(t, rt, refund(1, "a1"))
	dropSink = false
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.StatsMissingCallbacks != 1 || tl.StatsCallbacks != 0 || tl.StatsNil != 0 || tl.Successes != 1 {
		t.Fatalf("missing callback tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alert on missing callback: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (3) Duplicate callback -> stats_callbacks == 2, successes == 1.
	ts = ts.Add(time.Minute)
	dupSink = true
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: 39}
	runOne(t, rt, refund(1, "a1"))
	dupSink = false
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.StatsCallbacks != 2 || tl.Successes != 1 {
		t.Fatalf("dup callback tally = %+v", tl)
	}

	// (4) Exact equality ActualMutations == EstMutations -> no alert, underestimates == 0.
	ts = ts.Add(time.Minute)
	hEq, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a1"))
	accountPending(rt, hEq)
	est := hEq.lease.Request().WriteMutations()
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: int64(est)}
	rt.runCommit(context.Background(), []*held{hEq}, []store.CommitRequest{hEq.lease.Request()},
		func(h *held) int { return h.applied })
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.Underestimates != 0 || tl.ActualMutMax != int64(est) {
		t.Fatalf("exact equality tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alert on exact equality: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (5) Underestimate ActualMutations > EstMutations -> alert with counts, no workspace ID.
	ts = ts.Add(time.Minute)
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: int64(est) + 7}
	runOne(t, rt, refund(1, "a1"))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.Underestimates != 1 || tl.ActualMutMax != int64(est)+7 {
		t.Fatalf("underestimate tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 1 || (*alerts)[0].what != AlertCommitMutationUnderestimate ||
		(*alerts)[0].subject != fmt.Sprintf("lease=%s committed=1 estimated=%d actual=%d", r.LeaseID, est, est+7) ||
		strings.Contains((*alerts)[0].subject, "ws-secret") {
		t.Fatalf("underestimate alert = %+v", *alerts)
	}
	*alerts = nil
	alertsMu.Unlock()

	// (6) Underestimate when Committed == 0 (wholly refused) with ActualMutations > 0.
	ts = ts.Add(time.Minute)
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000, CommitVersion: 5},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: 3}
	runOne(t, rt, refund(1, "a1"))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.Refusals != 1 || tl.Underestimates != 1 {
		t.Fatalf("wholly refused underestimate tally = %+v", tl)
	}
	alertsMu.Lock()
	if len(*alerts) != 1 || (*alerts)[0].what != AlertCommitMutationUnderestimate ||
		(*alerts)[0].subject != "lease= committed=0 estimated=0 actual=3" {
		t.Fatalf("wholly refused underestimate alert = %+v", *alerts)
	}
	*alerts = nil
	alertsMu.Unlock()

	// (7) Mixed 2-lease batch: valid sibling commits and acks while malformed sibling drops,
	// no solo fanout occurs, and underestimate still alerts when valid CommitStat arrived.
	ts = ts.Add(time.Minute)
	rSib := store.LeaseRef{Workspace: "ws-secret-sib", LeaseID: "lease-u1-sib"}
	addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000, CommitVersion: 0},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	addFakeLease(db, rSib, store.Lease{State: "open", Allocation: 1000, Granted: 1000, CommitVersion: 0},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	hOk, dOk := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a1"))
	hBad, dBad := makeHeldLease(t, rSib, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "b1"))
	accountPending(rt, hOk, hBad)
	reqOk, reqBad := hOk.lease.Request(), hBad.lease.Request()
	estPair := reqOk.WriteMutations() + reqBad.WriteMutations()
	corruptIdx = 1
	wrapCalls = 0
	nextStats = &spannerpb.CommitResponse_CommitStats{MutationCount: int64(estPair) + 9}
	hOk.mu.Lock()
	hBad.mu.Lock()
	inv := rt.commit(context.Background(), []*held{hOk, hBad}, []store.CommitRequest{reqOk, reqBad})
	hOk.mu.Unlock()
	hBad.mu.Unlock()
	corruptIdx = -1
	if inv != 1 || wrapCalls != 1 {
		t.Fatalf("malformed sibling triggered fanout: inv=%d calls=%d", inv, wrapCalls)
	}
	if hOk.lease == nil || hOk.lease.version != 1 || dOk[0].acked() != 1 || hOk.quarantined {
		t.Fatalf("valid sibling not preserved: lease=%v ack=%d q=%v", hOk.lease, dOk[0].acked(), hOk.quarantined)
	}
	if hBad.lease != nil || dBad[0].acked() != 0 || hBad.quarantined {
		t.Fatalf("malformed sibling not cleanly dropped: lease=%v ack=%d q=%v", hBad.lease, dBad[0].acked(), hBad.quarantined)
	}
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.AcceptedEntries != 2 || tl.CommittedLeases != 1 || tl.Refusals != 0 || tl.Malformed != 1 ||
		tl.Failures != 1 || !reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) ||
		tl.Successes != 0 || tl.StatsCallbacks != 0 || tl.Underestimates != 0 {
		t.Fatalf("malformed sibling tally = %+v", tl)
	}
	alertsMu.Lock()
	wantSub := fmt.Sprintf("lease=%s committed=2 estimated=%d actual=%d", r.LeaseID, estPair, estPair+9)
	if len(*alerts) != 1 || (*alerts)[0].what != AlertCommitMutationUnderestimate ||
		(*alerts)[0].subject != wantSub || strings.Contains((*alerts)[0].subject, "ws-secret") {
		t.Fatalf("malformed sibling underestimate alert = %+v, want %q", *alerts, wantSub)
	}
	*alerts = nil
	alertsMu.Unlock()

	// (8) Shape classification: MaxManifestHolds 99 vs 100 (final ckpt 0), ChargedWinners 0 vs 1, ExecutedReturns 4 vs 5.
	makeManifest := func(n int) []record.Record {
		hh := make([]record.HeldHold, n)
		for i := range n {
			hh[i] = record.HeldHold{Auth: fmt.Sprintf("m%03d", i), Estimate: 1, Deadline: deadline, Boot: boot}
		}
		return []record.Record{chunkRec(1, hh...), manifestRec(2, digestOf(t, hh...), 1)}
	}
	nextStats = nil // also verifies shapes record even when CommitStats == nil
	ts = ts.Add(time.Minute)
	runOne(t, rt, makeManifest(99)...)
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeManifest100 != 0 {
		t.Fatalf("99 holds: ShapeManifest100 = %d, want 0", tl.ShapeManifest100)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, makeManifest(100)...)
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeManifest100 != 1 {
		t.Fatalf("100 holds: ShapeManifest100 = %d, want 1", tl.ShapeManifest100)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, ckpt(1, record.CheckpointOf{Final: true, KeyStatus: 7}))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeManifest100 != 0 {
		t.Fatalf("final ckpt 0 holds: ShapeManifest100 = %d, want 0", tl.ShapeManifest100)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, settle(1, "c0", 0, 0))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeChargedAccounting != 0 {
		t.Fatalf("charge 0: ShapeChargedAccounting = %d, want 0", tl.ShapeChargedAccounting)
	}
	ts = ts.Add(time.Minute)
	runOne(t, rt, settle(1, "c1", 1, 0))
	tl = rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	if tl.ShapeChargedAccounting != 1 {
		t.Fatalf("charge 1: ShapeChargedAccounting = %d, want 1", tl.ShapeChargedAccounting)
	}
	// 4 vs 5 executed returns summed across 2 accepted leases.
	r2 := store.LeaseRef{Workspace: "ws-secret-2", LeaseID: "lease-u2"}
	addFakeLease(db, r2, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
		[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
	runReturns := func(n1, n2 int) Tally {
		ts = ts.Add(time.Minute)
		var recs1, recs2 []record.Record
		for i := range n1 {
			recs1 = append(recs1, ckpt(int64(i+1), record.CheckpointOf{Return: 1, KeyStatus: 7}))
		}
		for i := range n2 {
			recs2 = append(recs2, ckpt(int64(i+1), record.CheckpointOf{Return: 1, KeyStatus: 7}))
		}
		h1, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs1...)
		h2, _ := makeHeldLease(t, r2, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs2...)
		accountPending(rt, h1, h2)
		rt.runCommit(context.Background(), []*held{h1, h2},
			[]store.CommitRequest{h1.lease.Request(), h2.lease.Request()},
			func(h *held) int { return h.applied })
		return rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
	}
	if tl := runReturns(2, 2); tl.ShapeReturnHeavy != 0 {
		t.Fatalf("4 returns: ShapeReturnHeavy = %d, want 0", tl.ShapeReturnHeavy)
	}
	if tl := runReturns(2, 3); tl.ShapeReturnHeavy != 1 {
		t.Fatalf("5 returns: ShapeReturnHeavy = %d, want 1", tl.ShapeReturnHeavy)
	}

	// (9) Tally.Line() quiet and active 34-field exact format, plus clamping at math.MaxInt64.
	quiet := Tally{WindowEnd: time.Date(2026, 12, 16, 1, 1, 0, 0, time.UTC), PeriodSeconds: 60, Rounds: 60}
	qLine := quiet.Line()
	if !strings.HasPrefix(qLine, "fastpath auditor: window_end=2026-12-16T01:01:00Z period_s=60 rounds=60 attempts=0 ") ||
		!strings.Contains(qLine, " failure_classes=none ") {
		t.Fatalf("quiet line = %q", qLine)
	}
	parsedQ, err := parseTallyLine(qLine)
	if err != nil || parsedQ.Rounds != 60 || parsedQ.PeriodSeconds != 60 {
		t.Fatalf("parse quiet line: %+v %v", parsedQ, err)
	}
	active := Tally{
		WindowEnd:              time.Date(2026, 12, 16, 1, 2, 0, 0, time.UTC),
		PeriodSeconds:          60,
		Rounds:                 12,
		Attempts:               8,
		Successes:              2,
		Failures:               5,
		Skipped:                1,
		FailureClasses:         map[string]int64{"malformed": 1, "DeadlineExceeded": 2, "local": 1, "InvalidArgument": 1},
		StatsCallbacks:         2,
		StatsMissingCallbacks:  0,
		StatsNil:               0,
		Underestimates:         1,
		LateAttempts:           1,
		LateTotal:              3,
		InFlight:               2,
		AcceptedEntries:        4,
		CommittedLeases:        2,
		Refusals:               1,
		Malformed:              1,
		PendingCount:           5,
		PendingBytes:           2048,
		OldestDeliveryAgeMs:    125,
		MaxBatch:               3,
		MaxBatchMs:             45,
		MaxRoundMs:             90,
		EstBytesSum:            satAdd64(math.MaxInt64-5, 100),
		EstBytesMax:            50000,
		EstMutSum:              1200,
		EstMutMax:              700,
		ActualMutSum:           1100,
		ActualMutMax:           650,
		ShapeManifest100:       1,
		ShapeChargedAccounting: 1,
		ShapeReturnHeavy:       1,
	}
	aLine := active.Line()
	if !strings.Contains(aLine, "failure_classes=DeadlineExceeded:2,InvalidArgument:1,local:1,malformed:1") {
		t.Fatalf("active failure_classes ordering: %q", aLine)
	}
	if strings.Contains(aLine, "ws-secret") || strings.Contains(aLine, "lease-") {
		t.Fatalf("active line leaked identifier: %q", aLine)
	}
	parsedA, err := parseTallyLine(aLine)
	if err != nil {
		t.Fatalf("parse active line: %v", err)
	}
	if parsedA.EstBytesSum != math.MaxInt64 || parsedA.LateTotal != 3 || parsedA.InFlight != 2 {
		t.Fatalf("parsed active = %+v", parsedA)
	}
}

func batchLeaseIDs(calls [][]store.CommitRequest) [][]string {
	out := make([][]string, len(calls))
	for i, call := range calls {
		ids := make([]string, len(call))
		for j, req := range call {
			ids[j] = req.Ref.LeaseID
		}
		out[i] = ids
	}
	return out
}

func measureOpenLease(t *testing.T, r store.LeaseRef, recs ...record.Record) (int, int) {
	t.Helper()
	h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, recs...)
	req := h.lease.Request()
	return req.WriteBytes(h.lease.packBytes()), req.WriteMutations()
}

func heldCommitCost(h *held) (int, int) {
	h.mu.Lock()
	defer h.mu.Unlock()
	req := h.lease.Request()
	return req.WriteBytes(h.lease.packBytes()), req.WriteMutations()
}

func TestBatching101LeaseOversizeSatAddAndBadSuffix(t *testing.T) {
	// (a) 101-lease regression: L000 splits strictly on bytes; the 100-lease suffix
	// L001..L100 (98 tiny refunds + two 250-hold manifests) fits maxCommitBytes and
	// splits strictly on maxCommitMutations between L099 and L100.
	ms := newMemStore()
	clock := &fakeClock{t: start}
	addOpen := func(id string, recs ...record.Record) (store.LeaseRef, []*fakeDelivery) {
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		var ds []*fakeDelivery
		for _, rec := range recs {
			ds = append(ds, on(t, r, rec))
		}
		return r, ds
	}
	const manifestHolds = 250
	hh250 := make([]record.HeldHold, manifestHolds)
	wantManifestAuths := make([]string, manifestHolds)
	for i := range manifestHolds {
		auth := fmt.Sprintf("h%03d", i)
		hh250[i] = record.HeldHold{Auth: auth, Estimate: 1, Deadline: deadline, Boot: boot}
		wantManifestAuths[i] = auth
	}
	dMan := digestOf(t, hh250...)

	var suffix98Bytes, suffix98Mut, tiny1Bytes int
	for i := 1; i <= 98; i++ {
		id := fmt.Sprintf("L%03d", i)
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		b, m := measureOpenLease(t, r, refund(1, "t"))
		if i == 1 {
			tiny1Bytes = b
		}
		suffix98Bytes += b
		suffix98Mut += m
	}
	r99 := store.LeaseRef{Workspace: "ws-L099", LeaseID: "L099"}
	r100 := store.LeaseRef{Workspace: "ws-L100", LeaseID: "L100"}
	manRecs := []record.Record{chunkRec(1, hh250...), manifestRec(2, dMan, 1)}
	man99Bytes, man99Mut := measureOpenLease(t, r99, manRecs...)
	man100Bytes, man100Mut := measureOpenLease(t, r100, manRecs...)
	suffix100Bytes := suffix98Bytes + man99Bytes + man100Bytes

	r0 := store.LeaseRef{Workspace: "ws-L000", LeaseID: "L000"}
	bigHB := hb(1, "big", 1, 1)
	bigBaseBytes, _ := measureOpenLease(t, r0, bigHB)
	needBasis := suffix100Bytes + 1024 - bigBaseBytes
	if needBasis > 0 {
		bigHB.Basis = bytes.Repeat([]byte("b"), needBasis*3/4+3)
	}
	bigBytes, _ := measureOpenLease(t, r0, bigHB)

	maxB := bigBytes + tiny1Bytes - 1
	maxM := man99Mut + man100Mut - 1
	if maxB > store.MaxCommitBytes || maxM > store.MaxCommitMutations {
		t.Fatalf("scaled caps exceed store limits: maxB=%d/%d maxM=%d/%d",
			maxB, store.MaxCommitBytes, maxM, store.MaxCommitMutations)
	}

	rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
		c.MaxBatch = 100
		c.maxCommitBytes = maxB
		c.maxCommitMutations = maxM
	})
	var allDeliveries []*fakeDelivery
	_, ds0 := addOpen("L000", bigHB)
	allDeliveries = append(allDeliveries, ds0...)
	handleAll(rt, ds0...)
	for i := 1; i <= 98; i++ {
		_, ds := addOpen(fmt.Sprintf("L%03d", i), refund(1, "t"))
		allDeliveries = append(allDeliveries, ds...)
		handleAll(rt, ds...)
	}
	_, ds99 := addOpen("L099", manRecs...)
	_, ds100 := addOpen("L100", manRecs...)
	allDeliveries = append(allDeliveries, ds99...)
	allDeliveries = append(allDeliveries, ds100...)
	handleAll(rt, ds99...)
	handleAll(rt, ds100...)

	// Verify exact isolation preconditions directly on the live held leases before round().
	for i := 0; i <= 100; i++ {
		id := fmt.Sprintf("L%03d", i)
		h := rt.held(id)
		h.mu.Lock()
		dirty, paused := h.lease != nil && h.lease.Dirty(), h.paused
		h.mu.Unlock()
		if !dirty || paused {
			t.Fatalf("lease %s precondition: dirty=%v paused=%v, want true false", id, dirty, paused)
		}
	}
	gotBigB, gotBigM := heldCommitCost(rt.held("L000"))
	gotTiny1B, gotTiny1M := heldCommitCost(rt.held("L001"))
	var got98B, got98M int
	for i := 1; i <= 98; i++ {
		b, m := heldCommitCost(rt.held(fmt.Sprintf("L%03d", i)))
		got98B += b
		got98M += m
	}
	got99B, got99M := heldCommitCost(rt.held("L099"))
	got100B, got100M := heldCommitCost(rt.held("L100"))
	if gotBigB > maxB || gotBigM > maxM {
		t.Fatalf("L000 must fit alone: bytes=%d/%d mut=%d/%d", gotBigB, maxB, gotBigM, maxM)
	}
	if gotBigB+gotTiny1B <= maxB {
		t.Fatalf("L000+L001 must exceed maxB: %d+%d <= %d", gotBigB, gotTiny1B, maxB)
	}
	if gotBigM+gotTiny1M > maxM {
		t.Fatalf("L000+L001 must fit maxM: %d+%d > %d", gotBigM, gotTiny1M, maxM)
	}
	if gotBigM+got98M+got99M > maxM {
		t.Fatalf("L000..L099 must fit maxM so L000 splits strictly on bytes: %d > %d", gotBigM+got98M+got99M, maxM)
	}
	if got98B+got99B+got100B > maxB {
		t.Fatalf("L001..L100 suffix must fit maxB: %d > %d", got98B+got99B+got100B, maxB)
	}
	if got98M+got99M > maxM {
		t.Fatalf("L001..L099 must fit maxM: %d > %d", got98M+got99M, maxM)
	}
	if got98M+got99M+got100M <= maxM || got99M+got100M <= maxM {
		t.Fatalf("L001..L100 and L099+L100 must exceed maxM: suffix=%d pair=%d maxM=%d",
			got98M+got99M+got100M, got99M+got100M, maxM)
	}
	if got99B > maxB || got99M > maxM || got100B > maxB || got100M > maxM {
		t.Fatalf("manifests must fit individually: L099=(%d,%d) L100=(%d,%d) cap=(%d,%d)",
			got99B, got99M, got100B, got100M, maxB, maxM)
	}
	for i, d := range allDeliveries {
		if d.acked() != 0 {
			t.Fatalf("delivery %d acked before round", i)
		}
	}

	round(rt)
	calls := ms.getCommits()
	wantMid := make([]string, 99)
	for i := range 99 {
		wantMid[i] = fmt.Sprintf("L%03d", i+1)
	}
	wantBatches := [][]string{{"L000"}, wantMid, {"L100"}}
	if got := batchLeaseIDs(calls); !reflect.DeepEqual(got, wantBatches) {
		t.Fatalf("batch layout = %v, want 3 batches ([L000], [L001..L099], [L100])", got)
	}
	for _, mc := range []struct {
		id  string
		req store.CommitRequest
	}{
		{"L099", calls[1][98]},
		{"L100", calls[2][0]},
	} {
		if mc.req.Ref.LeaseID != mc.id || mc.req.HoldsListedSeq == nil || *mc.req.HoldsListedSeq != 2 ||
			len(mc.req.PutChunks) != 0 || len(mc.req.PutHolds) != manifestHolds {
			t.Fatalf("%s manifest header mismatch: id=%s listed=%v chunks=%d holds=%d",
				mc.id, mc.req.Ref.LeaseID, mc.req.HoldsListedSeq, len(mc.req.PutChunks), len(mc.req.PutHolds))
		}
		gotAuths := make([]string, len(mc.req.PutHolds))
		for i, hold := range mc.req.PutHolds {
			if !hold.Listed || hold.Estimate != 1 || !bytes.Equal(hold.Boot, boot) {
				t.Fatalf("%s hold %d unexpected: %+v", mc.id, i, hold)
			}
			gotAuths[i] = hold.AuthorizationID
		}
		if !slices.Equal(gotAuths, wantManifestAuths) {
			t.Fatalf("%s manifest auths mismatch", mc.id)
		}
	}
	if len(allDeliveries) != 103 {
		t.Fatalf("expected 103 deliveries, got %d", len(allDeliveries))
	}
	for i, d := range allDeliveries {
		if d.acked() != 1 {
			t.Fatalf("delivery %d acked = %d, want 1", i, d.acked())
		}
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("unexpected alerts in 101-lease regression: %+v", *alerts)
	}
	alertsMu.Unlock()

	// (b1) Large PutChunks splits batches strictly on maxCommitBytes (not maxCommitMutations).
	msChunk := newMemStore()
	okCRef := store.LeaseRef{Workspace: "ws-okc", LeaseID: "A-ok"}
	chunkRef := store.LeaseRef{Workspace: "ws-chunk", LeaseID: "B-chunk"}
	chunkHolds := []record.HeldHold{{Auth: "ch1", Estimate: 10, Deadline: deadline, Boot: bytes.Repeat([]byte("c"), 16000)}}
	chunkRecord := chunkRec(1, chunkHolds...)
	okCB, okCM := measureOpenLease(t, okCRef, refund(1, "ok"))
	chCB, chCM := measureOpenLease(t, chunkRef, chunkRecord)
	chunkMaxB := chCB + okCB - 1
	chunkMaxM := okCM + chCM + 100
	if okCB > chunkMaxB || chCB > chunkMaxB || okCB+chCB <= chunkMaxB || okCM+chCM > chunkMaxM {
		t.Fatalf("PutChunks split precondition failed: ok=(%d,%d) ch=(%d,%d) cap=(%d,%d)",
			okCB, okCM, chCB, chCM, chunkMaxB, chunkMaxM)
	}
	msChunk.addLease(store.Lease{Ref: okCRef, State: "open", Allocation: 1000, Granted: 1000})
	msChunk.addLease(store.Lease{Ref: chunkRef, State: "open", Allocation: 1000, Granted: 1000})
	rtChunk, alertsChunk, _ := newOfflineRuntime(t, msChunk, clock, func(c *Config) {
		c.maxCommitBytes = chunkMaxB
		c.maxCommitMutations = chunkMaxM
	})
	dOkC := on(t, okCRef, refund(1, "ok"))
	dChC := on(t, chunkRef, chunkRecord)
	handleAll(rtChunk, dOkC, dChC)
	round(rtChunk)
	chCalls := msChunk.getCommits()
	if got := batchLeaseIDs(chCalls); !reflect.DeepEqual(got, [][]string{{"A-ok"}, {"B-chunk"}}) {
		t.Fatalf("PutChunks split batches = %v, want [[A-ok] [B-chunk]]", got)
	}
	wantChunkJSON := encoded(chunkHolds)
	if len(chCalls[1][0].PutChunks) != 1 || chCalls[1][0].PutChunks[0].Seq != 1 ||
		!bytes.Equal(chCalls[1][0].PutChunks[0].Holds, wantChunkJSON) {
		t.Fatalf("PutChunks payload mismatch: %+v", chCalls[1][0].PutChunks)
	}
	if dOkC.acked() != 1 || dChC.acked() != 1 || len(*alertsChunk) != 0 {
		t.Fatalf("PutChunks acks/alerts: ok=%d ch=%d alerts=%+v", dOkC.acked(), dChC.acked(), *alertsChunk)
	}

	// (b1m) Independent mutation-only batch split vs exact fit.
	for _, tc := range []struct {
		name      string
		delta     int
		wantCalls [][]string
	}{
		{"split at cap-1", -1, [][]string{{"A-m1"}, {"B-m2"}}},
		{"fit at exact cap", 0, [][]string{{"A-m1", "B-m2"}}},
	} {
		t.Run("mutation batch "+tc.name, func(t *testing.T) {
			msM := newMemStore()
			r1 := store.LeaseRef{Workspace: "ws-m1", LeaseID: "A-m1"}
			r2 := store.LeaseRef{Workspace: "ws-m2", LeaseID: "B-m2"}
			b1, m1 := measureOpenLease(t, r1, refund(1, "x"))
			b2, m2 := measureOpenLease(t, r2, refund(1, "y"))
			capM := m1 + m2 + tc.delta
			if b1+b2 > store.MaxCommitBytes || m1 > capM || m2 > capM {
				t.Fatalf("precondition failed: b=(%d,%d) m=(%d,%d) capM=%d", b1, b2, m1, m2, capM)
			}
			msM.addLease(store.Lease{Ref: r1, State: "open", Allocation: 1000, Granted: 1000})
			msM.addLease(store.Lease{Ref: r2, State: "open", Allocation: 1000, Granted: 1000})
			rtM, alertsM, _ := newOfflineRuntime(t, msM, clock, func(c *Config) {
				c.maxCommitBytes = store.MaxCommitBytes
				c.maxCommitMutations = capM
			})
			d1, d2 := on(t, r1, refund(1, "x")), on(t, r2, refund(1, "y"))
			handleAll(rtM, d1, d2)
			round(rtM)
			if got := batchLeaseIDs(msM.getCommits()); !reflect.DeepEqual(got, tc.wantCalls) {
				t.Fatalf("batches = %v, want %v", got, tc.wantCalls)
			}
			if d1.acked() != 1 || d2.acked() != 1 || len(*alertsM) != 0 {
				t.Fatalf("acks=[%d %d] alerts=%+v", d1.acked(), d2.acked(), *alertsM)
			}
		})
	}

	// (b2) Solo oversize (byte-only and mutation-only) isolates solo, fires AlertCommitTooLarge
	// once across retries, clears on a smaller commit, and re-fires on the next oversize.
	overHB := hb(1, "o", 1, 1)
	overHB.Basis = bytes.Repeat([]byte("x"), 20000)
	overHB2 := hb(3, "o2", 1, 1)
	overHB2.Basis = bytes.Repeat([]byte("y"), 20000)
	for _, tc := range []struct {
		name     string
		overRec1 record.Record
		overRec2 record.Record
		byteOnly bool
	}{
		{"byte-only", overHB, overHB2, true},
		{"mutation-only", settle(1, "s1", 1, 0), settle(3, "s2", 1, 0), false},
	} {
		t.Run("solo oversize "+tc.name, func(t *testing.T) {
			ms2 := newMemStore()
			okRef := store.LeaseRef{Workspace: "ws-ok", LeaseID: "A-ok"}
			overRef := store.LeaseRef{Workspace: "ws-over", LeaseID: "B-over"}
			okB, okM := measureOpenLease(t, okRef, refund(1, "ok"))
			ovB, ovM := measureOpenLease(t, overRef, tc.overRec1)
			capB, capM := store.MaxCommitBytes, store.MaxCommitMutations
			if tc.byteOnly {
				capB = ovB - 1
				if okB > capB || ovB <= capB || ovM > capM {
					t.Fatalf("byte-only precondition: ok=(%d,%d) ov=(%d,%d) cap=(%d,%d)", okB, okM, ovB, ovM, capB, capM)
				}
			} else {
				capM = ovM - 1
				if okM > capM || ovM <= capM || okB+ovB > capB {
					t.Fatalf("mutation-only precondition: ok=(%d,%d) ov=(%d,%d) cap=(%d,%d)", okB, okM, ovB, ovM, capB, capM)
				}
			}
			rt2, alerts2, alertsMu2 := newOfflineRuntime(t, ms2, clock, func(c *Config) {
				c.maxCommitBytes = capB
				c.maxCommitMutations = capM
			})
			ms2.addLease(store.Lease{Ref: overRef, State: "open", Allocation: 1000, Granted: 1000})
			ms2.addLease(store.Lease{Ref: okRef, State: "open", Allocation: 1000, Granted: 1000})
			dOk := on(t, okRef, refund(1, "ok"))
			dOver := on(t, overRef, tc.overRec1)
			handleAll(rt2, dOk, dOver)
			var failOver atomic.Bool
			failOver.Store(true)
			ms2.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(reqs) == 1 && reqs[0].Ref == overRef && failOver.Load() {
					return nil, time.Time{}, status.Error(codes.Unavailable, "retry"), true
				}
				return nil, time.Time{}, nil, false
			}
			round(rt2)
			if got := batchLeaseIDs(ms2.getCommits()); !reflect.DeepEqual(got, [][]string{{"A-ok"}, {"B-over"}}) {
				t.Fatalf("first round batches = %v, want [[A-ok] [B-over]]", got)
			}
			if dOk.acked() != 1 || dOver.acked() != 0 {
				t.Fatalf("after first round: ok=%d over=%d", dOk.acked(), dOver.acked())
			}
			round(rt2) // retry B-over still fails: alert must not repeat
			alertsMu2.Lock()
			if len(*alerts2) != 1 || (*alerts2)[0].what != AlertCommitTooLarge || (*alerts2)[0].subject != overRef.LeaseID {
				t.Fatalf("oversize alerts = %+v, want 1", *alerts2)
			}
			alertsMu2.Unlock()
			failOver.Store(false)
			round(rt2) // B-over succeeds: clears oversizeTold
			if dOver.acked() != 1 {
				t.Fatalf("B-over not acked after recovery")
			}
			handleAll(rt2, on(t, overRef, refund(2, "small")))
			round(rt2)
			dOver2 := on(t, overRef, tc.overRec2)
			handleAll(rt2, dOver2)
			round(rt2)
			if dOver2.acked() != 1 {
				t.Fatalf("second oversize not acked")
			}
			alertsMu2.Lock()
			if len(*alerts2) != 2 || (*alerts2)[1].what != AlertCommitTooLarge || (*alerts2)[1].subject != overRef.LeaseID {
				t.Fatalf("expected oversize alert to re-fire after clearing, got %+v", *alerts2)
			}
			alertsMu2.Unlock()
		})
	}

	// (b3) stopAtGap fires AlertCommitTooLarge independently on byte-only or mutation-only
	// oversize, and stays silent at exact equality on both axes.
	gapHB := hb(1, "gh", 1, 1)
	gapHB.Basis = bytes.Repeat([]byte("g"), 20000)
	for _, tc := range []struct {
		name      string
		rec       record.Record
		mode      string
		wantAlert bool
	}{
		{"byte-only oversize", gapHB, "byte", true},
		{"mutation-only oversize", settle(1, "gs", 1, 0), "mut", true},
		{"exact equality", settle(1, "ge", 1, 0), "exact", false},
	} {
		t.Run("stopAtGap "+tc.name, func(t *testing.T) {
			msG := newMemStore()
			gapRef := store.LeaseRef{Workspace: "ws-gap", LeaseID: "C-gap"}
			recB, recM := measureOpenLease(t, gapRef, tc.rec)
			capB, capM := store.MaxCommitBytes, store.MaxCommitMutations
			switch tc.mode {
			case "byte":
				capB = recB - 1
				if recB <= capB || recM > capM {
					t.Fatalf("byte precondition: (%d,%d) cap=(%d,%d)", recB, recM, capB, capM)
				}
			case "mut":
				capM = recM - 1
				if recB > capB || recM <= capM {
					t.Fatalf("mut precondition: (%d,%d) cap=(%d,%d)", recB, recM, capB, capM)
				}
			case "exact":
				capB, capM = recB, recM
			}
			msG.addLease(store.Lease{Ref: gapRef, State: "open", Allocation: 1000, Granted: 1000})
			rtG, alertsG, alertsMuG := newOfflineRuntime(t, msG, clock, func(c *Config) {
				c.maxCommitBytes = capB
				c.maxCommitMutations = capM
			})
			d1 := on(t, gapRef, tc.rec)
			dGap := on(t, gapRef, refund(3, "gap"))
			handleAll(rtG, d1, dGap)
			if d1.acked() != 1 || dGap.acked() != 1 || msG.stopForGapCalls != 1 {
				t.Fatalf("stopAtGap outcome: d1=%d dGap=%d stopForGap=%d", d1.acked(), dGap.acked(), msG.stopForGapCalls)
			}
			alertsMuG.Lock()
			overCount, gapCount := 0, 0
			for _, a := range *alertsG {
				if a.subject != gapRef.LeaseID {
					t.Fatalf("unexpected alert subject: %+v", a)
				}
				switch a.what {
				case AlertCommitTooLarge:
					overCount++
				case AlertGap:
					gapCount++
				}
			}
			alertsMuG.Unlock()
			wantOver := 0
			if tc.wantAlert {
				wantOver = 1
			}
			if overCount != wantOver || gapCount != 1 {
				t.Fatalf("alerts: over=%d (want %d) gap=%d (want 1)", overCount, wantOver, gapCount)
			}
		})
	}

	// (c) commitAll uses store.SatAdd so near-MaxInt byte sums cannot wrap negative.
	// Note: commitAll reads req.WriteMutations() directly from CommitRequest slice lengths,
	// so reqMut > math.MaxInt/2 is unreachable in memory on 64-bit without altering production
	// code; Lease.preflight mutation saturation is exercised in member_test.go and store.SatAdd
	// itself is verified below.
	if got := store.SatAdd(math.MaxInt/2+10000, math.MaxInt/2+10000); got != math.MaxInt {
		t.Fatalf("store.SatAdd overflow = %d, want math.MaxInt", got)
	}
	ms3 := newMemStore()
	rt3, alerts3, _ := newOfflineRuntime(t, ms3, clock)
	rt3.cfg.maxCommitBytes = math.MaxInt - 10
	rt3.cfg.maxCommitMutations = math.MaxInt
	var satDs []*fakeDelivery
	for _, id := range []string{"S1", "S2"} {
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		ms3.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		h, ds := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
		h.lease.wonBytes = (math.MaxInt/2 + 10000) * 3 / 4
		req := h.lease.Request()
		if reqB := req.WriteBytes(h.lease.packBytes()); reqB <= math.MaxInt/2 || reqB > rt3.cfg.maxCommitBytes {
			t.Fatalf("unexpected reqB = %d", reqB)
		}
		if reqM := req.WriteMutations(); reqM > math.MaxInt/2 {
			t.Fatalf("unexpected reqM = %d", reqM)
		}
		rt3.leases[id] = h
		accountPending(rt3, h)
		satDs = append(satDs, ds...)
	}
	round(rt3)
	if got := batchLeaseIDs(ms3.getCommits()); !reflect.DeepEqual(got, [][]string{{"S1"}, {"S2"}}) {
		t.Fatalf("SatAdd batch split = %v, want [[S1] [S2]]", got)
	}
	if !slices.Equal(acks(satDs...), []int{1, 1}) || len(*alerts3) != 0 {
		t.Fatalf("SatAdd acks=%v alerts=%+v", acks(satDs...), *alerts3)
	}

	// (d) replay with all-bad trailing suffix sets h.applied == len(h.pending).
	ms4 := newMemStore()
	rt4, _, _ := newOfflineRuntime(t, ms4, clock)
	badRef := store.LeaseRef{Workspace: "ws-bad", LeaseID: "L-bad"}
	ms4.addLease(store.Lease{Ref: badRef, State: "open", Allocation: 1000, Granted: 1000})
	b1 := &fakeDelivery{lease: badRef.LeaseID, data: []byte("{not json"), at: start}
	b2 := &fakeDelivery{lease: badRef.LeaseID, data: []byte("{still bad"), at: start}
	handleAll(rt4, b1, b2)
	hBad := rt4.held(badRef.LeaseID)
	hBad.mu.Lock()
	applied, pend := hBad.applied, len(hBad.pending)
	hBad.mu.Unlock()
	if applied != pend || pend != 2 {
		t.Fatalf("all-bad suffix: applied=%d pending=%d, want 2/2", applied, pend)
	}
}

func TestFanoutQuarantineAndNonLocalFailures(t *testing.T) {
	clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 0, 10, 0, time.UTC)}

	// (a)(i) Batch-shape primary-only store.LocalError -> fans out, all succeed, zero quarantine.
	ms := newMemStore()
	rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock)
	var ds []*fakeDelivery
	for _, id := range []string{"A1", "A2", "B"} {
		r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		d := on(t, r, refund(1, "x"))
		ds = append(ds, d)
		handleAll(rt, d)
	}
	ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if len(reqs) > 1 {
			return nil, time.Time{}, store.LocalError{Err: errors.New("batch-shape")}, true
		}
		return nil, time.Time{}, nil, false
	}
	round(rt)
	if got := acks(ds...); !slices.Equal(got, []int{1, 1, 1}) {
		t.Fatalf("batch-shape acks = %v, want [1 1 1]", got)
	}
	alertsMu.Lock()
	if len(*alerts) != 0 {
		t.Fatalf("batch-shape alerts = %+v, want none", *alerts)
	}
	alertsMu.Unlock()

	// (a)(ii), (b), (c) Recurring local/allow-listed errors on B, quarantine batching, and exit.
	localErrs := []struct {
		name string
		err  error
		code string
	}{
		{"InvalidArgument", status.Error(codes.InvalidArgument, "ws-secret bad"), "InvalidArgument"},
		{"FailedPrecondition", status.Error(codes.FailedPrecondition, "pre"), "FailedPrecondition"},
		{"OutOfRange", status.Error(codes.OutOfRange, "oor"), "OutOfRange"},
		{"LocalError bare", store.LocalError{Err: errors.New("ws-secret local")}, "local"},
		{"LocalError wrapped", fmt.Errorf("wrap: %w", store.LocalError{Err: errors.New("local")}), "local"},
	}
	for _, tc := range localErrs {
		t.Run(tc.name, func(t *testing.T) {
			ms := newMemStore()
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock)
			refs := map[string]store.LeaseRef{}
			d1 := map[string]*fakeDelivery{}
			for _, id := range []string{"A1", "A2", "B", "C"} {
				r := store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}
				refs[id] = r
				ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				d1[id] = on(t, r, refund(1, "x1"))
				handleAll(rt, d1[id])
			}
			var failB atomic.Bool
			failB.Store(true)
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if failB.Load() && slices.ContainsFunc(reqs, func(r store.CommitRequest) bool { return r.Ref.LeaseID == "B" }) {
					return nil, time.Time{}, tc.err, true
				}
				return nil, time.Time{}, nil, false
			}
			round(rt)
			for _, id := range []string{"A1", "A2", "C"} {
				if d1[id].acked() != 1 {
					t.Fatalf("%s not acked in same round", id)
				}
			}
			if d1["B"].acked() != 0 {
				t.Fatal("B should not be acked")
			}
			alertsMu.Lock()
			if len(*alerts) != 1 || (*alerts)[0].what != AlertLeaseQuarantined ||
				(*alerts)[0].subject != "lease=B code="+tc.code || strings.Contains((*alerts)[0].subject, "ws-secret") {
				t.Fatalf("alerts = %+v", *alerts)
			}
			alertsMu.Unlock()

			// (b) Quarantine batching across reload: [A1, A2] batch (len 2), [B] solo (1), [C] solo (1).
			ms.mu.Lock()
			ms.commitCalls = nil
			ms.mu.Unlock()
			for _, id := range []string{"A1", "A2", "C"} {
				handleAll(rt, on(t, refs[id], refund(2, "x2")))
			}
			round(rt)
			calls := ms.getCommits()
			if len(calls) != 3 || len(calls[0]) != 2 || len(calls[1]) != 1 || calls[1][0].Ref.LeaseID != "B" ||
				len(calls[2]) != 1 || calls[2][0].Ref.LeaseID != "C" {
				t.Fatalf("quarantine batching calls = %+v", calls)
			}
			alertsMu.Lock()
			if len(*alerts) != 1 {
				t.Fatalf("quarantine alert re-fired: %+v", *alerts)
			}
			alertsMu.Unlock()

			// (c) Repair B -> solo commit succeeds, leaves quarantine, rejoins batch with A1/A2, later fails alert again.
			failB.Store(false)
			round(rt)
			if d1["B"].acked() != 1 || rt.held("B").quarantined {
				t.Fatal("B did not leave quarantine after solo success")
			}
			ms.mu.Lock()
			ms.commitCalls = nil
			ms.mu.Unlock()
			handleAll(rt, on(t, refs["A1"], refund(3, "x3")), on(t, refs["A2"], refund(3, "x3")), on(t, refs["B"], refund(2, "x2")))
			round(rt)
			calls = ms.getCommits()
			if len(calls) != 1 || len(calls[0]) != 3 {
				t.Fatalf("rejoined batch calls = %+v, want 1 call of 3", calls)
			}
			failB.Store(true)
			handleAll(rt, on(t, refs["B"], refund(3, "x3")))
			round(rt)
			alertsMu.Lock()
			if len(*alerts) != 2 {
				t.Fatalf("expected alert to re-fire after re-entering quarantine, got %+v", *alerts)
			}
			alertsMu.Unlock()
		})
	}

	// (d) finish(B) clears quarantine; non-local error drops without fanout/quarantine;
	// solo fallback RefusedVersion/non-local does not quarantine; stopAtGap quarantines only on local.
	msNL := newMemStore()
	clockNL := &fakeClock{t: time.Date(2026, 12, 16, 1, 0, 10, 0, time.UTC)}
	rtNL, alertsNL, alertsMuNL := newOfflineRuntime(t, msNL, clockNL)
	rtNL.TakeTally(rtNL.InitTally(clockNL.now().Add(-10*time.Second)), clockNL.now().Add(time.Minute), 10, false)
	rA := store.LeaseRef{Workspace: "ws-a", LeaseID: "A"}
	rB := store.LeaseRef{Workspace: "ws-b", LeaseID: "B"}
	msNL.addLease(store.Lease{Ref: rA, State: "open", Allocation: 1000, Granted: 1000})
	msNL.addLease(store.Lease{Ref: rB, State: "open", Allocation: 1000, Granted: 1000})
	nonLocalList := []struct {
		err       error
		wantClass string
	}{
		{errors.New("plain"), "other"},
		{fmt.Errorf("wrap: %w", errors.New("plain")), "other"},
		{nilGRPCStatusErr{}, "other"},
		{fmt.Errorf("wrap: %w", nilGRPCStatusErr{}), "other"},
		{store.ErrCreditRowsIncomplete, "other"},
		{store.ErrCreditRowsChanged, "other"},
		{status.Error(codes.Aborted, "a"), "Aborted"},
		{status.Error(codes.Unavailable, "u"), "Unavailable"},
		{status.Error(codes.ResourceExhausted, "r"), "ResourceExhausted"},
		{status.Error(codes.DeadlineExceeded, "d"), "DeadlineExceeded"},
		{status.Error(codes.Canceled, "c"), "Canceled"},
		{status.Error(codes.Internal, "i"), "Internal"},
		{status.Error(codes.Unknown, "uk"), "Unknown"},
		{spanner.ToSpannerError(errors.New("uk2")), "Unknown"},
		{status.Error(codes.PermissionDenied, "p"), "PermissionDenied"},
		{status.Error(codes.Unauthenticated, "ua"), "Unauthenticated"},
		{status.Error(codes.NotFound, "nf"), "NotFound"},
		{status.Error(codes.AlreadyExists, "ae"), "AlreadyExists"},
		{status.Error(codes.DataLoss, "dl"), "DataLoss"},
		{status.Error(codes.Unimplemented, "ui"), "Unimplemented"},
		{okGRPCStatusErr{}, "OK"},
		{context.Canceled, "Canceled"},
		{context.DeadlineExceeded, "DeadlineExceeded"},
		{fmt.Errorf("wrap: %w", context.DeadlineExceeded), "DeadlineExceeded"},
		{spanner.ToSpannerError(context.Canceled), "Canceled"},
	}
	dNLA := on(t, rA, refund(1, "a"))
	dNLB := on(t, rB, refund(1, "b"))
	handleAll(rtNL, dNLA, dNLB)
	for i, tc := range nonLocalList {
		clockNL.advance(time.Minute)
		msNL.mu.Lock()
		msNL.commitCalls = nil
		msNL.mu.Unlock()
		msNL.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, tc.err, true
		}
		round(rtNL)
		if got := batchLeaseIDs(msNL.getCommits()); !reflect.DeepEqual(got, [][]string{{"A", "B"}}) {
			t.Fatalf("non-local %v batches = %v, want [[A B]]", tc.err, got)
		}
		if dNLA.acked() != 0 || dNLB.acked() != 0 {
			t.Fatalf("non-local %v acked deliveries: [%d %d]", tc.err, dNLA.acked(), dNLB.acked())
		}
		if rtNL.held("A").quarantined || rtNL.held("B").quarantined {
			t.Fatalf("non-local %v quarantined a lease", tc.err)
		}
		tl := rtNL.TakeTally(minuteEnd(clockNL.now()), clockNL.now().Add(time.Minute), 60, true)
		wantClasses := map[string]int64{tc.wantClass: 1}
		if tl.Attempts != 1 || tl.Failures != 1 || tl.Successes != 0 || tl.Skipped != 0 ||
			tl.AcceptedEntries != 0 || tl.Malformed != 0 || !reflect.DeepEqual(tl.FailureClasses, wantClasses) {
			t.Fatalf("non-local %v tally = %+v, want Failures=1 classes=%v", tc.err, tl, wantClasses)
		}
		rtNL.tallyMu.Lock()
		streak := rtNL.failStreak
		rtNL.tallyMu.Unlock()
		if streak != i+1 {
			t.Fatalf("non-local %v streak = %d, want %d", tc.err, streak, i+1)
		}
		alertsMuNL.Lock()
		gotAlerts := slices.Clone(*alertsNL)
		*alertsNL = nil
		alertsMuNL.Unlock()
		if i+1 < SustainedCommitFailurePeriods {
			if len(gotAlerts) != 0 {
				t.Fatalf("non-local %v alerts before threshold = %+v", tc.err, gotAlerts)
			}
		} else {
			wantSub := fmt.Sprintf("periods=%d classes=%s:1", i+1, tc.wantClass)
			if len(gotAlerts) != 1 || gotAlerts[0].what != AlertCommitFailuresRepeated || gotAlerts[0].subject != wantSub {
				t.Fatalf("non-local %v alerts = %+v, want %s (%q)", tc.err, gotAlerts, AlertCommitFailuresRepeated, wantSub)
			}
		}
	}
	// RefusedVersion or Unavailable during solo fallback does not quarantine.
	clockNL.advance(time.Minute)
	msNL.mu.Lock()
	msNL.commitCalls = nil
	msNL.mu.Unlock()
	msNL.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if len(reqs) == 2 {
			return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
		}
		if reqs[0].Ref == rA {
			return []store.CommitResult{{Ref: rA, Refused: store.RefusedVersion}}, clockNL.now(), nil, true
		}
		return nil, time.Time{}, status.Error(codes.Unavailable, "solo"), true
	}
	round(rtNL)
	if got := batchLeaseIDs(msNL.getCommits()); !reflect.DeepEqual(got, [][]string{{"A", "B"}, {"A"}, {"B"}}) {
		t.Fatalf("solo fallback batches = %v, want [[A B] [A] [B]]", got)
	}
	if rtNL.held("A").quarantined || rtNL.held("B").quarantined {
		t.Fatal("RefusedVersion/Unavailable during solo fallback quarantined a lease")
	}
	tlSF := rtNL.TakeTally(minuteEnd(clockNL.now()), clockNL.now().Add(time.Minute), 60, false)
	if tlSF.Attempts != 3 || tlSF.Successes != 1 || tlSF.Failures != 2 || tlSF.Refusals != 1 || tlSF.AcceptedEntries != 1 ||
		!reflect.DeepEqual(tlSF.FailureClasses, map[string]int64{"InvalidArgument": 1, "Unavailable": 1}) {
		t.Fatalf("solo fallback tally = %+v", tlSF)
	}
	// finish clears quarantine.
	hA := rtNL.held("A")
	hA.mu.Lock()
	hA.quarantined, hA.cellBlockedTold, hA.oversizeTold = true, true, true
	rtNL.finish(hA)
	if hA.quarantined || hA.cellBlockedTold || hA.oversizeTold {
		t.Fatal("finish did not clear quarantine flags")
	}
	hA.mu.Unlock()

	// Sustained non-local failure streak (AlertCommitFailuresRepeated) driven through the
	// real commit path, firing outside tallyMu.
	msS := newMemStore()
	cS := &fakeClock{t: time.Date(2026, 12, 16, 2, 0, 10, 0, time.UTC)}
	msS.now = cS.now
	var lockFreeDuringAlert bool
	var repAlerts []alertEntry
	var repMu sync.Mutex
	var rtS *Runtime
	rtS, err := New(Config{
		Store: msS, Skew: 2 * time.Second, CommitEvery: time.Hour, MaxBatch: 10, Retry: time.Millisecond,
		ForgetAfter: time.Hour, Grace: time.Minute, MaxLife: 5 * time.Minute, Records: &fakeRecords{},
		Wait: time.Second, Clock: cS.now, calls: newInFlight(),
		Alert: func(subject, what string) {
			if what == AlertCommitFailuresRepeated {
				if rtS.tallyMu.TryLock() {
					lockFreeDuringAlert = true
					rtS.tallyMu.Unlock()
				}
				repMu.Lock()
				repAlerts = append(repAlerts, alertEntry{subject: subject, what: what})
				repMu.Unlock()
			}
		},
	})
	if err != nil {
		t.Fatal(err)
	}
	rS := store.LeaseRef{Workspace: "ws-s", LeaseID: "LS"}
	msS.addLease(store.Lease{Ref: rS, State: "open", Allocation: 1000, Granted: 1000})
	tBase := time.Date(2026, 12, 16, 2, 1, 0, 0, time.UTC)
	rtS.InitTally(tBase.Add(-30 * time.Second))
	nextSeq := int64(1)
	commitOne := func(ctx context.Context, hook func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool)) {
		h := rtS.held(rS.LeaseID)
		h.mu.Lock()
		empty := len(h.pending) == 0
		if !empty && h.lease == nil {
			rtS.replay(context.Background(), h, 0)
		}
		h.mu.Unlock()
		if empty {
			handleAll(rtS, on(t, rS, refund(nextSeq, fmt.Sprintf("s%d", nextSeq))))
			nextSeq++
		}
		msS.mu.Lock()
		msS.onCommit = hook
		msS.mu.Unlock()
		rtS.commitAll(ctx)
		rtS.workers.Wait()
	}
	getStreak := func() int {
		rtS.tallyMu.Lock()
		defer rtS.tallyMu.Unlock()
		return rtS.failStreak
	}
	checkStreak := func(label string, wantStreak, wantAlerts int) {
		t.Helper()
		if got := getStreak(); got != wantStreak {
			t.Fatalf("%s: streak = %d, want %d", label, got, wantStreak)
		}
		repMu.Lock()
		n := len(repAlerts)
		repMu.Unlock()
		if n != wantAlerts {
			t.Fatalf("%s: repAlerts = %d, want %d (%+v)", label, n, wantAlerts, repAlerts)
		}
	}
	failWith := func(e error) func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		return func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, e, true
		}
	}
	succeedHook := func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		return nil, time.Time{}, nil, false
	}

	// Period 1: non-local failure (streak 1).
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "down")))
	tlS := rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"Unavailable": 1}) {
		t.Fatalf("period 1 tally = %+v", tlS)
	}
	checkStreak("period 1", 1, 0)

	// Quiet period: streak preserved (1).
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	checkStreak("quiet", 1, 0)

	// Period with recordStreak=false: ignored (still 1).
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "down")))
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 30, false)
	checkStreak("recordStreak=false", 1, 0)

	// Mixed period with success + malformed non-local (streak 2).
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), succeedHook)
	commitOne(context.Background(), func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		return []store.CommitResult{{Ref: rS, NewVersion: 2, State: "bogus"}}, cS.now(), nil, true
	})
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Successes != 1 || tlS.Failures != 1 || tlS.Malformed != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"malformed": 1}) {
		t.Fatalf("mixed period tally = %+v", tlS)
	}
	checkStreak("mixed", 2, 0)

	// Shutdown-canceled failure (ctx.Err() != nil -> nonLocal=false): streak stays 2.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	cctx, ccancel := context.WithCancel(context.Background())
	commitOne(cctx, func(context.Context, []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		ccancel()
		return nil, time.Time{}, context.Canceled, true
	})
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"Canceled": 1}) {
		t.Fatalf("canceled period tally = %+v", tlS)
	}
	checkStreak("canceled", 2, 0)

	// Request-local failure only (InvalidArgument): streak stays 2.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.InvalidArgument, "bad")))
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"InvalidArgument": 1}) {
		t.Fatalf("local period tally = %+v", tlS)
	}
	checkStreak("local-only", 2, 0)

	// Period 3 non-local: streak 3 -> alert fires outside tallyMu.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.DeadlineExceeded, "slow")))
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Failures != 1 || !reflect.DeepEqual(tlS.FailureClasses, map[string]int64{"DeadlineExceeded": 1}) {
		t.Fatalf("period 3 tally = %+v", tlS)
	}
	checkStreak("period 3", 3, 1)
	if repAlerts[0].subject != "periods=3 classes=DeadlineExceeded:1" || !lockFreeDuringAlert {
		t.Fatalf("repAlerts[0] = %+v, lockFree=%v", repAlerts[0], lockFreeDuringAlert)
	}

	// Period 4 non-local: alert continues firing.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "still down")))
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	checkStreak("period 4", 4, 2)
	if repAlerts[1].subject != "periods=4 classes=Unavailable:1" {
		t.Fatalf("repAlerts[1] = %+v", repAlerts[1])
	}

	// Success-only period resets streak to 0.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), succeedHook)
	tlS = rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	if tlS.Successes != 1 || tlS.Failures != 0 {
		t.Fatalf("success period tally = %+v", tlS)
	}
	checkStreak("success reset", 0, 2)

	// FlushTally with a non-local failure does not advance streak.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "flush fail")))
	rtS.FlushTally(tBase.Add(-time.Second), time.Date(2026, 12, 16, 2, 0, 30, 0, time.UTC))
	checkStreak("FlushTally", 0, 2)

	// Next non-local period advances streak to 1 with no new alert.
	cS.advance(time.Minute)
	tBase = tBase.Add(time.Minute)
	commitOne(context.Background(), failWith(status.Error(codes.Unavailable, "after reset")))
	rtS.TakeTally(tBase, tBase.Add(20*time.Second), 60, true)
	checkStreak("after reset", 1, 2)
}

func TestCellBlockedAndRestartExit(t *testing.T) {
	clock := &fakeClock{t: start}
	small := refund(1, "a1")
	big := refund(2, "a2")
	big.Boot = bytes.Repeat([]byte("z"), 400)
	probe := load(t, "open")
	cs, _ := probe.recordCost(small)
	cb, _ := probe.recordCost(big)
	cellCap := emptyPackBytes + cs.packBytes + 10
	if emptyPackBytes+cb.packBytes <= cellCap {
		t.Fatal("big winner must exceed cellCap")
	}

	// Owner path with valid prefix + already-quarantined transition -> pack_cell_limit alerts once.
	ms := newMemStore()
	r := store.LeaseRef{Workspace: "ws-cb", LeaseID: "L-cb"}
	ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
	rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
		c.maxPackBytes = cellCap
		c.maxPackCellBytes = cellCap
	})
	h := rt.held(r.LeaseID)
	h.mu.Lock()
	rt.quarantine(h, "InvalidArgument") // already quarantined
	h.mu.Unlock()
	d1 := on(t, r, small)
	d2 := on(t, r, big)
	handleAll(rt, d1, d2)
	if ms.stopForGapCalls != 0 {
		t.Fatalf("cellBlocked called StopForGap")
	}
	h.mu.Lock()
	if !h.cellBlocked || !h.paused || h.pending[1].bad || h.applied != 1 {
		t.Fatalf("owner cellBlocked state: cell=%v paused=%v bad=%v applied=%d",
			h.cellBlocked, h.paused, h.pending[1].bad, h.applied)
	}
	h.mu.Unlock()
	// Repeated dropLease retries of a failing prefix do not re-fire pack_cell_limit.
	var failPrefix atomic.Bool
	failPrefix.Store(true)
	ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if failPrefix.CompareAndSwap(true, false) {
			return nil, time.Time{}, status.Error(codes.Unavailable, "retry"), true
		}
		return nil, time.Time{}, nil, false
	}
	round(rt) // fails prefix, drops lease, reloads & replays d1 + d2 (hits cellBlocked again without re-alerting)
	// Prefix lands solo and acks d1; d2 remains unacked; pack_cell_limit does not re-fire.
	round(rt)
	if d1.acked() != 1 || d2.acked() != 0 {
		t.Fatalf("after prefix commit: d1=%d d2=%d", d1.acked(), d2.acked())
	}
	round(rt) // clean round with paused lease does not ack d2 or re-alert
	if d2.acked() != 0 {
		t.Fatal("d2 acked while cellBlocked")
	}
	alertsMu.Lock()
	got := slices.Clone(*alerts)
	alertsMu.Unlock()
	if len(got) != 2 || got[1].subject != "lease=L-cb code=pack_cell_limit" {
		t.Fatalf("alerts = %+v, want InvalidArgument then single pack_cell_limit", got)
	}

	// Restart exit after repair (higher cell cap on fresh Runtime).
	rt2, alerts2, _ := newOfflineRuntime(t, ms, clock)
	d2b := on(t, r, big)
	handleAll(rt2, d2b)
	round(rt2)
	if d2b.acked() != 1 || rt2.held(r.LeaseID).quarantined || len(*alerts2) != 0 {
		t.Fatalf("owner restart after repair failed: ack=%d q=%v alerts=%+v",
			d2b.acked(), rt2.held(r.LeaseID).quarantined, *alerts2)
	}

	// Empty prefix owner path + restart exit after external closure.
	rEmpty := store.LeaseRef{Workspace: "ws-cbe", LeaseID: "L-cbe"}
	ms.addLease(store.Lease{Ref: rEmpty, State: "open", Allocation: 1000, Granted: 1000})
	bigFirst := refund(1, "a1")
	bigFirst.Boot = bytes.Repeat([]byte("z"), 400)
	de := on(t, rEmpty, bigFirst)
	handleAll(rt, de)
	ms.mu.Lock()
	ms.commitCalls = nil
	ms.mu.Unlock()
	round(rt)
	if de.acked() != 0 || len(ms.getCommits()) != 0 {
		t.Fatalf("empty prefix cellBlocked: ack=%d commits=%d", de.acked(), len(ms.getCommits()))
	}
	ms.mu.Lock()
	ms.leases[rEmpty].lease.State = "closed"
	ms.mu.Unlock()
	rt3, alerts3, _ := newOfflineRuntime(t, ms, clock)
	de2 := on(t, rEmpty, bigFirst)
	handleAll(rt3, de2)
	round(rt3)
	if de2.acked() != 1 || len(ms.getCommits()) != 0 || len(*alerts3) != 0 {
		t.Fatalf("restart after external close: ack=%d commits=%d alerts=%+v",
			de2.acked(), len(ms.getCommits()), *alerts3)
	}

	// Drain path (1): nonempty prefix + oversized drain row, repeated prefix failure and reload
	// without re-alerting, solo isolation beside a healthy sibling, exact persisted winners,
	// unchanged cursor, tick acks, suppressed reads, and restart after repair.
	dRowSmall := store.DrainRow{AuthorizationID: "d1", RecordID: "rd1", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"}
	dRowBig := store.DrainRow{AuthorizationID: "d2", RecordID: "rd2", Kind: "refund", Estimate: 1, Money: bytes.Repeat([]byte("a"), 500), Cause: "c"}
	drainSmallLen := len(encoded(load(t, "draining").drainWinner(dRowSmall)))
	drainBigLen := len(encoded(load(t, "draining").drainWinner(dRowBig)))
	drainCellCap := emptyPackBytes + drainSmallLen + 10
	if emptyPackBytes+drainBigLen <= drainCellCap {
		t.Fatalf("big drain winner %d must exceed drainCellCap %d", emptyPackBytes+drainBigLen, drainCellCap)
	}
	msD := newMemStore()
	rD := store.LeaseRef{Workspace: "ws-cbd", LeaseID: "L-cbd"}
	rDSib := store.LeaseRef{Workspace: "ws-cbs", LeaseID: "A-cbs"}
	msD.addLease(store.Lease{
		Ref: rD, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msD.addLease(store.Lease{Ref: rDSib, State: "open", Allocation: 1000, Granted: 1000})
	msD.addDrain(rD, dRowSmall, dRowBig)
	rtD, alertsD, alertsMuD := newOfflineRuntime(t, msD, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	var failDrainPrefix atomic.Int32
	failDrainPrefix.Store(2)
	msD.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
		if len(reqs) == 1 && reqs[0].Ref == rD && failDrainPrefix.Add(-1) >= 0 {
			return nil, time.Time{}, status.Error(codes.Unavailable, "prefix fail"), true
		}
		return nil, time.Time{}, nil, false
	}
	t1 := on(t, rD, tick(1, fence.Add(3*time.Second)))
	t2 := on(t, rD, tick(2, fence.Add(4*time.Second)))
	handleAll(rtD, t1, t2)
	if msD.getReadDrainCalls() != 1 {
		t.Fatalf("readDrainCalls = %d, want 1", msD.getReadDrainCalls())
	}
	hD := rtD.held(rD.LeaseID)
	hD.mu.Lock()
	if !hD.cellBlocked || !hD.drainPaused || !hD.quarantined || !hD.cursor.IsZero() {
		t.Fatalf("drain cellBlocked state: cell=%v drainPaused=%v q=%v cursor=%v",
			hD.cellBlocked, hD.drainPaused, hD.quarantined, hD.cursor)
	}
	hD.mu.Unlock()
	if t1.acked() != 0 || t2.acked() != 0 {
		t.Fatalf("ticks acked before prefix commit: [%d %d]", t1.acked(), t2.acked())
	}
	// Failure 1 -> dropLease and reload; ticks stay unacked until clean round; no pack persisted.
	round(rtD)
	if t1.acked() != 0 || t2.acked() != 0 || len(msD.leases[rD].packs) != 0 {
		t.Fatalf("after fail 1: t1=%d t2=%d packs=%d", t1.acked(), t2.acked(), len(msD.leases[rD].packs))
	}
	round(rtD) // clean round acks skipped t1, t2 once each
	if t1.acked() != 1 || t2.acked() != 1 {
		t.Fatalf("after fail 1 clean round: t1=%d t2=%d", t1.acked(), t2.acked())
	}
	// Failure 2 -> re-reads drain, hits cellBlocked again without re-alerting, fails and reloads again.
	t3 := on(t, rD, tick(3, fence.Add(5*time.Second)))
	handleAll(rtD, t3)
	if msD.getReadDrainCalls() != 2 {
		t.Fatalf("readDrainCalls = %d, want 2", msD.getReadDrainCalls())
	}
	round(rtD)
	if t3.acked() != 0 || len(msD.leases[rD].packs) != 0 {
		t.Fatalf("after fail 2: t3=%d packs=%d", t3.acked(), len(msD.leases[rD].packs))
	}
	round(rtD)
	if t3.acked() != 1 {
		t.Fatalf("after fail 2 clean round: t3=%d", t3.acked())
	}
	// Third attempt succeeds solo alongside healthy sibling A-cbs.
	msD.mu.Lock()
	msD.commitCalls = nil
	msD.mu.Unlock()
	dSib := on(t, rDSib, refund(1, "sib"))
	t4 := on(t, rD, tick(4, fence.Add(6*time.Second)))
	handleAll(rtD, dSib, t4)
	if msD.getReadDrainCalls() != 3 {
		t.Fatalf("readDrainCalls = %d, want 3", msD.getReadDrainCalls())
	}
	round(rtD)
	if got := batchLeaseIDs(msD.getCommits()); !reflect.DeepEqual(got, [][]string{{"A-cbs"}, {"L-cbd"}}) {
		t.Fatalf("drain prefix isolation batches = %v, want [[A-cbs] [L-cbd]]", got)
	}
	assertPacksWinners(t, "drain persisted prefix", msD.leases[rD].packs, 1, map[string]string{"d1": "rd1"})
	if dSib.acked() != 1 || t4.acked() != 1 {
		t.Fatalf("after prefix persist: sib=%d t4=%d", dSib.acked(), t4.acked())
	}
	hD.mu.Lock()
	if !hD.cellBlocked || !hD.drainPaused || !hD.cursor.IsZero() {
		t.Fatalf("post-prefix state: cell=%v drainPaused=%v cursor=%v", hD.cellBlocked, hD.drainPaused, hD.cursor)
	}
	hD.mu.Unlock()
	t5 := on(t, rD, tick(5, fence.Add(7*time.Second)))
	handleAll(rtD, t5)
	if msD.getReadDrainCalls() != 3 {
		t.Fatalf("subsequent tick read drain: %d, want 3", msD.getReadDrainCalls())
	}
	msD.mu.Lock()
	msD.commitCalls = nil
	msD.mu.Unlock()
	round(rtD)
	if len(msD.getCommits()) != 0 || t5.acked() != 1 {
		t.Fatalf("suppressed tick round: commits=%d t5=%d", len(msD.getCommits()), t5.acked())
	}
	alertsMuD.Lock()
	if len(*alertsD) != 1 || (*alertsD)[0].subject != "lease=L-cbd code=pack_cell_limit" {
		t.Fatalf("drain cellBlocked alerts = %+v, want single pack_cell_limit", *alertsD)
	}
	alertsMuD.Unlock()
	// Restart after repair applies offending d2 without duplicating d1.
	rtD2, alertsD2, _ := newOfflineRuntime(t, msD, clock)
	t6 := on(t, rD, tick(6, fence.Add(8*time.Second)))
	handleAll(rtD2, t6)
	round(rtD2)
	if t6.acked() != 1 || len(*alertsD2) != 0 {
		t.Fatalf("drain restart failed: ack=%d alerts=%+v", t6.acked(), *alertsD2)
	}
	assertPacksWinners(t, "drain after repair", msD.leases[rD].packs, 2, map[string]string{"d1": "rd1", "d2": "rd2"})

	// Drain path (2): empty prefix (only oversized drain row) + restart after external closure.
	msDE := newMemStore()
	rDE := store.LeaseRef{Workspace: "ws-cbde", LeaseID: "L-cbde"}
	msDE.addLease(store.Lease{
		Ref: rDE, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msDE.addDrain(rDE, dRowBig)
	rtDE, alertsDE, alertsMuDE := newOfflineRuntime(t, msDE, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	te1 := on(t, rDE, tick(1, fence.Add(3*time.Second)))
	handleAll(rtDE, te1)
	hDE := rtDE.held(rDE.LeaseID)
	hDE.mu.Lock()
	if !hDE.cellBlocked || !hDE.drainPaused || hDE.lease.Dirty() || !hDE.cursor.IsZero() {
		t.Fatalf("empty drain cellBlocked state: cell=%v drainPaused=%v dirty=%v cursor=%v",
			hDE.cellBlocked, hDE.drainPaused, hDE.lease.Dirty(), hDE.cursor)
	}
	hDE.mu.Unlock()
	round(rtDE)
	if len(msDE.getCommits()) != 0 || len(msDE.leases[rDE].packs) != 0 || te1.acked() != 1 {
		t.Fatalf("empty drain round: commits=%d packs=%d te1=%d",
			len(msDE.getCommits()), len(msDE.leases[rDE].packs), te1.acked())
	}
	te2 := on(t, rDE, tick(2, fence.Add(4*time.Second)))
	handleAll(rtDE, te2)
	round(rtDE)
	if msDE.getReadDrainCalls() != 1 || te2.acked() != 1 || len(msDE.getCommits()) != 0 {
		t.Fatalf("empty drain suppressed tick: reads=%d te2=%d commits=%d",
			msDE.getReadDrainCalls(), te2.acked(), len(msDE.getCommits()))
	}
	alertsMuDE.Lock()
	if len(*alertsDE) != 1 || (*alertsDE)[0].subject != "lease=L-cbde code=pack_cell_limit" {
		t.Fatalf("empty drain alerts = %+v", *alertsDE)
	}
	alertsMuDE.Unlock()
	msDE.mu.Lock()
	msDE.leases[rDE].lease.State = "closed"
	msDE.mu.Unlock()
	rtDE2, alertsDE2, _ := newOfflineRuntime(t, msDE, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	te3 := on(t, rDE, tick(3, fence.Add(5*time.Second)))
	handleAll(rtDE2, te3)
	round(rtDE2)
	if te3.acked() != 1 || len(msDE.getCommits()) != 0 || len(msDE.leases[rDE].packs) != 0 ||
		len(*alertsDE2) != 0 || !rtDE2.held(rDE.LeaseID).done {
		t.Fatalf("empty drain restart after close: te3=%d commits=%d packs=%d alerts=%+v done=%v",
			te3.acked(), len(msDE.getCommits()), len(msDE.leases[rDE].packs), *alertsDE2, rtDE2.held(rDE.LeaseID).done)
	}

	// Drain path (3): nonempty persisted prefix followed by restart after external closure.
	msDC := newMemStore()
	rDC := store.LeaseRef{Workspace: "ws-cbdc", LeaseID: "L-cbdc"}
	msDC.addLease(store.Lease{
		Ref: rDC, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msDC.addDrain(rDC, dRowSmall, dRowBig)
	rtDC, _, _ := newOfflineRuntime(t, msDC, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	tc1 := on(t, rDC, tick(1, fence.Add(3*time.Second)))
	handleAll(rtDC, tc1)
	round(rtDC)
	assertPacksWinners(t, "drain close prefix", msDC.leases[rDC].packs, 1, map[string]string{"d1": "rd1"})
	msDC.mu.Lock()
	msDC.commitCalls = nil
	msDC.leases[rDC].lease.State = "closed"
	msDC.mu.Unlock()
	rtDC2, alertsDC2, _ := newOfflineRuntime(t, msDC, clock, func(c *Config) {
		c.maxPackBytes = drainCellCap
		c.maxPackCellBytes = drainCellCap
	})
	tc2 := on(t, rDC, tick(2, fence.Add(4*time.Second)))
	handleAll(rtDC2, tc2)
	round(rtDC2)
	if tc2.acked() != 1 || len(msDC.getCommits()) != 0 || len(*alertsDC2) != 0 || !rtDC2.held(rDC.LeaseID).done {
		t.Fatalf("nonempty drain restart after close: tc2=%d commits=%d alerts=%+v done=%v",
			tc2.acked(), len(msDC.getCommits()), *alertsDC2, rtDC2.held(rDC.LeaseID).done)
	}
	assertPacksWinners(t, "drain close unchanged", msDC.leases[rDC].packs, 1, map[string]string{"d1": "rd1"})
}

func TestAcceptCommitResultsAndS41StateValidation(t *testing.T) {
	ts := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
	r := store.LeaseRef{Workspace: "ws-acc", LeaseID: "L-acc"}
	rSib := store.LeaseRef{Workspace: "ws-sib", LeaseID: "L-sib"}
	faultSeq := int64(1)

	type leaseSetup string
	const (
		setupOpen       leaseSetup = "open"
		setupDraining   leaseSetup = "draining"
		setupBoundary   leaseSetup = "boundary"
		setupFromDrain  leaseSetup = "from_drain"
		setupMaxVersion leaseSetup = "max_version"
	)

	makeTarget := func(t *testing.T, ms *memStore, kind leaseSetup, hookErr error) (*held, *fakeDelivery, store.Lease) {
		t.Helper()
		l := store.Lease{Ref: r, State: "open", CommitVersion: 3, Allocation: 100, Granted: 100}
		switch kind {
		case setupDraining, setupBoundary:
			l.State = "draining"
			l.FenceTime = spanner.NullTime{Time: fence, Valid: true}
		case setupFromDrain:
			l.State = "draining"
			l.AppliedSeq = 1
			l.FenceTime = spanner.NullTime{Time: fence, Valid: true}
			l.BoundarySeq = spanner.NullInt64{Int64: 1, Valid: true}
		case setupMaxVersion:
			l.CommitVersion = math.MaxInt64
		}
		ms.addLease(l)
		mem, err := Load(r, store.Loaded{Lease: l}, 2*time.Second)
		if err != nil {
			t.Fatal(err)
		}
		if err := mem.LoadWinners(l, nil); err != nil {
			t.Fatal(err)
		}
		var rec record.Record
		switch kind {
		case setupBoundary:
			rec = tick(1, fence.Add(3*time.Second))
			rec.Lease = r.LeaseID
			if out, err := mem.Apply(rec, start); err != nil || out != Applied {
				t.Fatalf("apply boundary tick: (%v, %v)", out, err)
			}
			if mem.Request().Boundary == nil {
				t.Fatal("expected non-nil Boundary")
			}
			// Clear draining so acceptCommitResults's req.Boundary != nil guard is tested in isolation.
			mem.draining = false
		case setupFromDrain:
			if err := mem.ApplyRow(store.DrainRow{AuthorizationID: "da", RecordID: "dr1", Kind: "refund",
				Estimate: 1, Money: []byte(`{}`), Cause: "c"}); err != nil {
				t.Fatal(err)
			}
			rec = tick(1, fence.Add(3*time.Second))
			rec.Lease = r.LeaseID
			if len(mem.Request().Winners) != 1 || !mem.Request().Winners[0].FromDrain {
				t.Fatal("expected FromDrain winner")
			}
			// Clear draining so acceptCommitResults's FromDrain guard is tested in isolation.
			mem.draining = false
		default:
			rec = refund(l.AppliedSeq+1, "a")
			rec.Lease = r.LeaseID
			if out, err := mem.Apply(rec, start); err != nil || out != Applied {
				t.Fatalf("apply refund: (%v, %v)", out, err)
			}
		}
		if hookErr != nil {
			mem.onCommitted = func(store.CommitResult) error { return hookErr }
		}
		d := on(t, r, rec)
		h := &held{
			id:      r.LeaseID,
			ref:     r,
			lease:   mem,
			pending: []*handled{{d: d, r: rec, receivedAt: start}},
			applied: 1,
		}
		return h, d, l
	}

	malformedCases := []struct {
		name      string
		kind      leaseSetup
		singleRes []store.CommitResult // result slice for a 1-lease request of r
		batchWide bool                 // wrong cardinality or zero commitTs: drops entire batch
		cts       time.Time
		hook      error
	}{
		{"wrong cardinality empty", setupOpen, nil, true, ts, nil},
		{"wrong cardinality extra", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}, {}}, true, ts, nil},
		{"zero commitTs", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, true, time.Time{}, nil},
		{"mismatched ref", setupOpen, []store.CommitResult{{Ref: store.LeaseRef{Workspace: "w", LeaseID: "other"}, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"unrecognized refusal bogus", setupOpen, []store.CommitResult{{Ref: r, Refused: "bogus"}}, false, ts, nil},
		{"unrecognized refusal RefusedNoHold", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedNoHold}}, false, ts, nil},
		{"refusal nonzero NewVersion", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, NewVersion: 4}}, false, ts, nil},
		{"refusal nonempty State", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, State: "open"}}, false, ts, nil},
		{"refusal nonempty Faults", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, Faults: []int64{1}}}, false, ts, nil},
		{"refusal non-nil AuditFault", setupOpen, []store.CommitResult{{Ref: r, Refused: store.RefusedVersion, AuditFault: &faultSeq}}, false, ts, nil},
		{"success state closed", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "closed"}}, false, ts, nil},
		{"success state empty", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: ""}}, false, ts, nil},
		{"success state bogus", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "bogus"}}, false, ts, nil},
		{"S41 boundary with open", setupBoundary, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"S41 FromDrain with open", setupFromDrain, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"S41 already draining with open", setupDraining, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, nil},
		{"NewVersion 0", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 0, State: "open"}}, false, ts, nil},
		{"NewVersion == ReadVersion", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 3, State: "open"}}, false, ts, nil},
		{"NewVersion == ReadVersion+2", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 5, State: "open"}}, false, ts, nil},
		{"ReadVersion MaxInt64", setupMaxVersion, []store.CommitResult{{Ref: r, NewVersion: math.MinInt64, State: "open"}}, false, ts, nil},
		{"Committed hook error", setupOpen, []store.CommitResult{{Ref: r, NewVersion: 4, State: "open"}}, false, ts, errors.New("boom")},
	}

	// Exercise the full malformed matrix through primary commitAll, solo fallback, and stopAtGap.
	for _, tc := range malformedCases {
		t.Run("primary/"+tc.name, func(t *testing.T) {
			clock := &fakeClock{t: ts}
			ms := newMemStore()
			h, d, _ := makeTarget(t, ms, tc.kind, tc.hook)
			ms.addLease(store.Lease{Ref: rSib, State: "open", CommitVersion: 0, Allocation: 100, Granted: 100})
			hSib, dSibs := makeHeldLease(t, rSib, store.Lease{State: "open", CommitVersion: 0, Allocation: 100, Granted: 100}, refund(1, "s"))
			dSib := dSibs[0]
			var sawRecover, targetDropped, sibDropped bool
			var targetQ, sibQ bool
			var sibVer int64
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.beforeRecover = func() {
					sawRecover = true
					h.mu.Lock()
					targetDropped, targetQ = h.lease == nil, h.quarantined
					h.mu.Unlock()
					hSib.mu.Lock()
					sibDropped, sibQ = hSib.lease == nil, hSib.quarantined
					if hSib.lease != nil {
						sibVer = hSib.lease.version
					}
					hSib.mu.Unlock()
				}
			})
			rt.leases[r.LeaseID] = h
			rt.leases[rSib.LeaseID] = hSib
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if tc.batchWide && len(tc.singleRes) != 1 {
					if len(tc.singleRes) == 0 {
						return nil, tc.cts, nil, true
					}
					return []store.CommitResult{
						{Ref: r, NewVersion: 4, State: "open"},
						{Ref: rSib, NewVersion: 1, State: "open"},
						{},
					}, tc.cts, nil, true
				}
				return []store.CommitResult{
					tc.singleRes[0],
					{Ref: rSib, NewVersion: 1, State: "open"},
				}, tc.cts, nil, true
			}
			rt.commitAll(context.Background())
			rt.workers.Wait()
			if !sawRecover {
				t.Fatal("expected recovery claim for dropped lease")
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L-acc", "L-sib"}}) {
				t.Fatalf("primary malformed triggered fanout: %v", got)
			}
			if !targetDropped || targetQ || d.acked() != 0 {
				t.Fatalf("target state: dropped=%v q=%v ack=%d", targetDropped, targetQ, d.acked())
			}
			tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
			if tc.batchWide {
				if !sibDropped || sibQ || dSib.acked() != 0 {
					t.Fatalf("batch-wide malformed did not drop sibling: dropped=%v q=%v ack=%d", sibDropped, sibQ, dSib.acked())
				}
				if tl.AcceptedEntries != 2 || tl.CommittedLeases != 0 || tl.Malformed != 2 {
					t.Fatalf("batch-wide tally = %+v", tl)
				}
			} else {
				if sibDropped || sibQ || sibVer != 1 || dSib.acked() != 1 {
					t.Fatalf("valid sibling not committed independently: dropped=%v q=%v ver=%d ack=%d", sibDropped, sibQ, sibVer, dSib.acked())
				}
				if tl.AcceptedEntries != 2 || tl.CommittedLeases != 1 || tl.Malformed != 1 {
					t.Fatalf("per-entry tally = %+v", tl)
				}
			}
			if tl.Refusals != 0 || tl.Failures != 1 || tl.Successes != 0 || tl.StatsCallbacks != 0 ||
				!reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) {
				t.Fatalf("primary tally = %+v", tl)
			}
			alertsMu.Lock()
			if len(*alerts) != 0 {
				t.Fatalf("unexpected alerts: %+v", *alerts)
			}
			alertsMu.Unlock()
		})

		t.Run("solo_fallback/"+tc.name, func(t *testing.T) {
			clock := &fakeClock{t: ts}
			ms := newMemStore()
			h, d, _ := makeTarget(t, ms, tc.kind, tc.hook)
			ms.addLease(store.Lease{Ref: rSib, State: "open", CommitVersion: 0, Allocation: 100, Granted: 100})
			hSib, dSibs := makeHeldLease(t, rSib, store.Lease{State: "open", CommitVersion: 0, Allocation: 100, Granted: 100}, refund(1, "s"))
			dSib := dSibs[0]
			var sawRecover, targetDropped, targetQ bool
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.beforeRecover = func() {
					sawRecover = true
					h.mu.Lock()
					targetDropped, targetQ = h.lease == nil, h.quarantined
					h.mu.Unlock()
				}
			})
			rt.leases[r.LeaseID] = h
			rt.leases[rSib.LeaseID] = hSib
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(reqs) == 2 {
					return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
				}
				if reqs[0].Ref == r {
					return tc.singleRes, tc.cts, nil, true
				}
				return []store.CommitResult{{Ref: rSib, NewVersion: 1, State: "open"}}, ts, nil, true
			}
			rt.commitAll(context.Background())
			rt.workers.Wait()
			if !sawRecover {
				t.Fatal("expected recovery claim in solo fallback")
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L-acc", "L-sib"}, {"L-acc"}, {"L-sib"}}) {
				t.Fatalf("solo fallback calls = %v", got)
			}
			if !targetDropped || targetQ || d.acked() != 0 || dSib.acked() != 1 || hSib.quarantined {
				t.Fatalf("solo fallback state: dropped=%v q=%v dAck=%d sibAck=%d sibQ=%v",
					targetDropped, targetQ, d.acked(), dSib.acked(), hSib.quarantined)
			}
			tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
			if tl.Attempts != 3 || tl.Successes != 1 || tl.Failures != 2 || tl.AcceptedEntries != 2 ||
				tl.CommittedLeases != 1 || tl.Malformed != 1 || tl.Refusals != 0 ||
				!reflect.DeepEqual(tl.FailureClasses, map[string]int64{"InvalidArgument": 1, "malformed": 1}) {
				t.Fatalf("solo fallback tally = %+v", tl)
			}
			alertsMu.Lock()
			if len(*alerts) != 0 {
				t.Fatalf("unexpected alerts: %+v", *alerts)
			}
			alertsMu.Unlock()
		})

		t.Run("stopAtGap/"+tc.name, func(t *testing.T) {
			clock := &fakeClock{t: ts}
			ms := newMemStore()
			h, d, _ := makeTarget(t, ms, tc.kind, tc.hook)
			gapRec := refund(h.lease.applied+5, "gap")
			gapRec.Lease = r.LeaseID
			dGap := on(t, r, gapRec)
			h.pending = append(h.pending, &handled{d: dGap, r: gapRec, receivedAt: start})
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				return tc.singleRes, tc.cts, nil, true
			}
			rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock)
			h.mu.Lock()
			ok := rt.stopAtGap(context.Background(), h, 1)
			dropped, q := h.lease == nil, h.quarantined
			h.mu.Unlock()
			if ok || !dropped || q || ms.getStopForGapCalls() != 0 || d.acked() != 0 || dGap.acked() != 0 {
				t.Fatalf("stopAtGap: ok=%v dropped=%v q=%v stopCalls=%d acks=[%d %d]",
					ok, dropped, q, ms.getStopForGapCalls(), d.acked(), dGap.acked())
			}
			if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L-acc"}}) {
				t.Fatalf("stopAtGap commits = %v", got)
			}
			tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
			if tl.Attempts != 1 || tl.Successes != 0 || tl.Failures != 1 || tl.Malformed != 1 ||
				tl.AcceptedEntries != 1 || !reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) {
				t.Fatalf("stopAtGap tally = %+v", tl)
			}
			alertsMu.Lock()
			if len(*alerts) != 0 {
				t.Fatalf("unexpected alerts: %+v", *alerts)
			}
			alertsMu.Unlock()
		})
	}

	// Positive stopAtGap control: valid prefix commit stops the lease and acks both deliveries.
	t.Run("stopAtGap/valid", func(t *testing.T) {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, setupOpen, nil)
		gapRec := refund(h.lease.applied+5, "gap")
		gapRec.Lease = r.LeaseID
		dGap := on(t, r, gapRec)
		h.pending = append(h.pending, &handled{d: dGap, r: gapRec, receivedAt: start})
		rt, alerts, _ := newOfflineRuntime(t, ms, clock)
		h.mu.Lock()
		ok := rt.stopAtGap(context.Background(), h, 1)
		h.mu.Unlock()
		if !ok || ms.getStopForGapCalls() != 1 || d.acked() != 1 || dGap.acked() != 1 ||
			len(*alerts) != 1 || (*alerts)[0].what != AlertGap {
			t.Fatalf("valid stopAtGap: ok=%v stopCalls=%d acks=[%d %d] alerts=%+v",
				ok, ms.getStopForGapCalls(), d.acked(), dGap.acked(), *alerts)
		}
	})

	// Mixed 3-lease batch: valid sibling commits, clean refusal drops, malformed drops, no fanout.
	t.Run("mixed batch valid refused malformed", func(t *testing.T) {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		r1 := store.LeaseRef{Workspace: "w", LeaseID: "L1-ok"}
		r2 := store.LeaseRef{Workspace: "w", LeaseID: "L2-ref"}
		r3 := store.LeaseRef{Workspace: "w", LeaseID: "L3-bad"}
		for _, lr := range []store.LeaseRef{r1, r2, r3} {
			ms.addLease(store.Lease{Ref: lr, State: "open", Allocation: 100, Granted: 100})
		}
		var dropped [3]bool
		var rtM *Runtime
		rtM, alertsM, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.beforeRecover = func() {
				for i, id := range []string{"L1-ok", "L2-ref", "L3-bad"} {
					hi := rtM.held(id)
					hi.mu.Lock()
					dropped[i] = hi.lease == nil
					hi.mu.Unlock()
				}
			}
		})
		d1, d2, d3 := on(t, r1, refund(1, "a")), on(t, r2, refund(1, "b")), on(t, r3, refund(1, "c"))
		handleAll(rtM, d1, d2, d3)
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{
				{Ref: r1, NewVersion: 1, State: "open"},
				{Ref: r2, Refused: store.RefusedVersion},
				{Ref: r3, NewVersion: 1, State: "bogus"},
			}, ts, nil, true
		}
		rtM.commitAll(context.Background())
		rtM.workers.Wait()
		if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"L1-ok", "L2-ref", "L3-bad"}}) {
			t.Fatalf("mixed batch calls = %v", got)
		}
		if dropped != [3]bool{false, true, true} || !slices.Equal(acks(d1, d2, d3), []int{1, 0, 0}) {
			t.Fatalf("mixed batch dropped=%v acks=%v", dropped, acks(d1, d2, d3))
		}
		if len(*alertsM) != 0 {
			t.Fatalf("mixed batch alerts = %+v", *alertsM)
		}
		tl := rtM.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.AcceptedEntries != 3 || tl.CommittedLeases != 1 || tl.Refusals != 1 || tl.Malformed != 1 ||
			tl.Failures != 1 || tl.Successes != 0 || !reflect.DeepEqual(tl.FailureClasses, map[string]int64{"malformed": 1}) {
			t.Fatalf("mixed batch tally = %+v", tl)
		}
	})

	// Recognized refusals increment refusals, not malformed, through commitAll.
	for _, refCode := range []store.Refusal{store.RefusedVersion, store.RefusedClosed, store.RefusedGap, store.RefusedBoundary} {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, setupOpen, nil)
		var dropped bool
		rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.beforeRecover = func() {
				h.mu.Lock()
				dropped = h.lease == nil
				h.mu.Unlock()
			}
		})
		rt.leases[r.LeaseID] = h
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: r, Refused: refCode}}, ts, nil, true
		}
		rt.commitAll(context.Background())
		rt.workers.Wait()
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if !dropped || d.acked() != 0 || tl.Refusals != 1 || tl.Malformed != 0 || tl.Successes != 1 || tl.Failures != 0 {
			t.Fatalf("refusal %q: dropped=%v ack=%d tl=%+v", refCode, dropped, d.acked(), tl)
		}
	}

	// S41 positive cases through commitAll: open accepts open/draining; draining-only accept draining.
	for _, st := range []string{"open", "draining"} {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, setupOpen, nil)
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		rt.leases[r.LeaseID] = h
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: r, NewVersion: 4, State: st}}, ts, nil, true
		}
		rt.commitAll(context.Background())
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.CommittedLeases != 1 || tl.Malformed != 0 || d.acked() != 1 {
			t.Fatalf("open -> %s: tl=%+v ack=%d", st, tl, d.acked())
		}
	}
	for _, kind := range []leaseSetup{setupBoundary, setupFromDrain, setupDraining} {
		clock := &fakeClock{t: ts}
		ms := newMemStore()
		h, d, _ := makeTarget(t, ms, kind, nil)
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		rt.leases[r.LeaseID] = h
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return []store.CommitResult{{Ref: r, NewVersion: 4, State: "draining"}}, ts, nil, true
		}
		rt.commitAll(context.Background())
		tl := rt.TakeTally(minuteEnd(ts), ts.Add(time.Minute), 60, true)
		if tl.CommittedLeases != 1 || tl.Malformed != 0 || d.acked() != 1 {
			t.Fatalf("S41 %s -> draining: tl=%+v ack=%d", kind, tl, d.acked())
		}
	}
}

func waitForMutexWaiter(t *testing.T, frameSub string, earlyDone <-chan struct{}, what string) {
	t.Helper()
	limit := time.Now().Add(5 * time.Second)
	buf := make([]byte, 64<<10)
	for {
		select {
		case <-earlyDone:
			t.Fatalf("%s returned before contending on mutex", what)
		default:
		}
		for {
			n := runtime.Stack(buf, true)
			if n < len(buf) {
				for _, g := range strings.Split(string(buf[:n]), "\n\n") {
					hdr, _, _ := strings.Cut(g, "\n")
					if strings.Contains(g, frameSub) &&
						(strings.Contains(hdr, "sync.Mutex.Lock") || strings.Contains(hdr, "semacquire")) {
						return
					}
				}
				break
			}
			buf = make([]byte, len(buf)*2)
		}
		if time.Now().After(limit) {
			t.Fatalf("%s did not block on mutex within 5s", what)
		}
		runtime.Gosched()
	}
}

func assertPacksWinners(t *testing.T, label string, packs []store.Pack, wantPacks int, want map[string]string) {
	t.Helper()
	if len(packs) != wantPacks {
		t.Fatalf("%s: packs = %d, want %d", label, len(packs), wantPacks)
	}
	got := map[string]string{}
	for _, p := range packs {
		for _, w := range p.Winners {
			if prev, dup := got[w.AuthorizationID]; dup {
				t.Fatalf("%s: duplicate winner for %s (%s and %s)", label, w.AuthorizationID, prev, w.RecordID)
			}
			got[w.AuthorizationID] = w.RecordID
		}
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("%s: winners = %v, want %v", label, got, want)
	}
}

func TestDrainCapacityPauseDeterministic(t *testing.T) {
	for _, mode := range []string{"success", "refusal", "lost_reply"} {
		t.Run(mode, func(t *testing.T) {
			ms := newMemStore()
			r := store.LeaseRef{Workspace: "ws-dp", LeaseID: "L-dp"}
			ms.addLease(store.Lease{
				Ref: r, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
				FenceTime:   spanner.NullTime{Time: fence, Valid: true},
				BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
			})
			row1 := store.DrainRow{AuthorizationID: "a1", RecordID: "d1", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"}
			row2 := store.DrainRow{AuthorizationID: "a2", RecordID: "d2", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"}
			ms.addDrain(r, row1, row2)
			w1Len := len(encoded(load(t, "draining").drainWinner(row1)))
			w2Len := len(encoded(load(t, "draining").drainWinner(row2)))
			packCap := emptyPackBytes + w1Len + 1 // fits 1 winner, not 2
			if emptyPackBytes+w1Len > packCap || emptyPackBytes+w1Len+1+w2Len <= packCap || emptyPackBytes+w2Len > packCap {
				t.Fatalf("packCap precondition: w1=%d w2=%d cap=%d", w1Len, w2Len, packCap)
			}

			clock := &fakeClock{t: start}
			rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
				c.maxPackBytes = packCap
			})
			t1 := on(t, r, tick(1, fence.Add(3*time.Second)))
			t2 := on(t, r, tick(2, fence.Add(4*time.Second)))
			t3 := on(t, r, tick(3, fence.Add(5*time.Second)))
			t4 := on(t, r, tick(4, fence.Add(6*time.Second)))
			var ackOrder []int
			var ackMu sync.Mutex
			for i, d := range []*fakeDelivery{t1, t2, t3, t4} {
				idx := i + 1
				d.onAck = func() {
					ackMu.Lock()
					ackOrder = append(ackOrder, idx)
					ackMu.Unlock()
				}
			}
			handleAll(rt, t1, t2, t3, t4)
			if ms.getReadDrainCalls() != 1 {
				t.Fatalf("readDrainCalls = %d, want 1", ms.getReadDrainCalls())
			}
			h := rt.held(r.LeaseID)
			h.mu.Lock()
			if !h.drainPaused || !h.capacityPaused.Load() || !h.cursor.IsZero() || h.applied != 4 {
				t.Fatalf("paused state: drainPaused=%v cap=%v cursor=%v applied=%d",
					h.drainPaused, h.capacityPaused.Load(), h.cursor, h.applied)
			}
			if got := acks(t1, t2, t3, t4); !slices.Equal(got, []int{0, 0, 0, 0}) {
				t.Fatalf("acked before commit: %v", got)
			}

			var injectOnce atomic.Bool
			injectOnce.Store(mode != "success")
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if !injectOnce.CompareAndSwap(true, false) {
					return nil, time.Time{}, nil, false
				}
				if mode == "refusal" {
					// Simulate another member committing a1 (bumping version).
					ms.mu.Lock()
					_, ts := ms.applyCommitLocked(reqs)
					ms.mu.Unlock()
					return []store.CommitResult{{Ref: r, Refused: store.RefusedVersion}}, ts, nil, true
				}
				// lost_reply: lands, returns error.
				ms.mu.Lock()
				_, _ = ms.applyCommitLocked(reqs)
				ms.mu.Unlock()
				return nil, time.Time{}, errInjected, true
			}

			// Force TryLock contention while holding h.mu; wait until commitAll is actually parked
			// on h.mu.Lock() via capacityPaused before releasing h.mu.
			done := make(chan struct{})
			go func() {
				round(rt)
				close(done)
			}()
			waitForMutexWaiter(t, "(*Runtime).commitAll", done, "contended commitAll")
			if got := len(ms.getCommits()); got != 0 {
				t.Fatalf("commit ran while h.mu was held: %d calls", got)
			}
			h.mu.Unlock()
			within(t, 5*time.Second, "contended commitAll", func() { <-done })

			if mode == "success" {
				if !slices.Equal(acks(t1, t2, t3, t4), []int{1, 1, 1, 1}) || !slices.Equal(ackOrder, []int{1, 2, 3, 4}) {
					t.Fatalf("ack order = %v acks = %v, want [1 2 3 4]", ackOrder, acks(t1, t2, t3, t4))
				}
				assertPacksWinners(t, "success prefix", ms.leases[r].packs, 1, map[string]string{"a1": "d1"})
			} else {
				// Immediately after refusal or lost reply, zero ticks may be acknowledged.
				if got := acks(t1, t2, t3, t4); !slices.Equal(got, []int{0, 0, 0, 0}) {
					t.Fatalf("%s acked immediately after %s: %v, want [0 0 0 0]", mode, mode, got)
				}
				assertPacksWinners(t, mode+" prefix", ms.leases[r].packs, 1, map[string]string{"a1": "d1"})
				// Clean round acks skipped T1..T4 after recovery reload.
				round(rt)
				if !slices.Equal(acks(t1, t2, t3, t4), []int{1, 1, 1, 1}) || !slices.Equal(ackOrder, []int{1, 2, 3, 4}) {
					t.Fatalf("%s ack order after clean round = %v acks = %v, want [1 2 3 4]", mode, ackOrder, acks(t1, t2, t3, t4))
				}
			}
			// Next tick T5 advances suffix with ReadDrainSince #2.
			t5 := on(t, r, tick(5, fence.Add(7*time.Second)))
			handleAll(rt, t5)
			if ms.getReadDrainCalls() != 2 {
				t.Fatalf("readDrainCalls after T5 = %d, want 2", ms.getReadDrainCalls())
			}
			round(rt)
			if t5.acked() != 1 {
				t.Fatal("T5 not acked")
			}
			assertPacksWinners(t, mode+" final", ms.leases[r].packs, 2, map[string]string{"a1": "d1", "a2": "d2"})
		})
	}
}

func TestLostReplyPausedSuffixFIFOOffline(t *testing.T) {
	clock := &fakeClock{t: start}
	r1 := refund(1, "a1")
	w1Len := len(encoded(load(t, "open").terminalWinner(r1)))
	packCap := emptyPackBytes + w1Len + 1 // fits 1 winner, pauses 2nd

	setup := func(t *testing.T) (*memStore, *Runtime, *[]alertEntry, *sync.Mutex, store.LeaseRef, store.LeaseRef, *fakeDelivery, *fakeDelivery, *fakeDelivery, *[]int) {
		t.Helper()
		ms := newMemStore()
		rA := store.LeaseRef{Workspace: "ws-a", LeaseID: "A"}
		rB := store.LeaseRef{Workspace: "ws-b", LeaseID: "B"}
		ms.addLease(store.Lease{Ref: rA, State: "open", Allocation: 1000, Granted: 1000})
		ms.addLease(store.Lease{Ref: rB, State: "open", Allocation: 1000, Granted: 1000})
		rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.maxPackBytes = packCap
		})
		var order []int
		var omu sync.Mutex
		dA1 := on(t, rA, settle(1, "a1", 10, 0))
		dA2 := on(t, rA, settle(2, "a2", 20, 0))
		dB1 := on(t, rB, settle(1, "b1", 5, 0))
		dA1.onAck = func() { omu.Lock(); order = append(order, 1); omu.Unlock() }
		dA2.onAck = func() { omu.Lock(); order = append(order, 2); omu.Unlock() }
		handleAll(rt, dA1, dA2, dB1)
		if !rt.held("A").paused || rt.held("A").applied != 1 {
			t.Fatalf("A not paused after prefix: paused=%v applied=%d", rt.held("A").paused, rt.held("A").applied)
		}
		return ms, rt, alerts, alertsMu, rA, rB, dA1, dA2, dB1, &order
	}

	// (1) Primary lands, reply lost with InvalidArgument -> solo retries receive RefusedVersion.
	t.Run("primary lands lost with InvalidArgument", func(t *testing.T) {
		ms, rt, alerts, alertsMu, rA, _, dA1, dA2, _, order := setup(t)
		var first atomic.Bool
		first.Store(true)
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if first.CompareAndSwap(true, false) {
				ms.mu.Lock()
				_, _ = ms.applyCommitLocked(reqs)
				ms.mu.Unlock()
				return nil, time.Time{}, status.Error(codes.InvalidArgument, "injected"), true
			}
			return nil, time.Time{}, nil, false
		}
		round(rt)
		if dA1.acked() != 0 || dA2.acked() != 0 {
			t.Fatalf("acked after ambiguous primary/refused solo: %d %d", dA1.acked(), dA2.acked())
		}
		alertsMu.Lock()
		if len(*alerts) != 0 {
			t.Fatalf("unexpected quarantine alerts: %+v", *alerts)
		}
		alertsMu.Unlock()
		tl := rt.TakeTally(minuteEnd(clock.now()), clock.now().Add(time.Minute), 60, true)
		if tl.Refusals < 2 {
			t.Fatalf("expected refusals >= 2 from solo retries, got %+v", tl)
		}
		round(rt)
		if dA1.acked() != 1 || dA2.acked() != 1 || !slices.Equal(*order, []int{1, 2}) {
			t.Fatalf("FIFO ack after suffix commit: %d %d order=%v", dA1.acked(), dA2.acked(), *order)
		}
		if ms.leases[rA].lease.Consumed != 30 {
			t.Fatalf("A consumed = %d, want 30", ms.leases[rA].lease.Consumed)
		}
	})

	// (2) Primary fails before commit with InvalidArgument; solo A lands & reply lost (Unavailable or InvalidArgument); B fails solo.
	for _, soloErr := range []error{status.Error(codes.Unavailable, "lost"), status.Error(codes.InvalidArgument, "lost")} {
		t.Run("solo A lost with "+errorClass(soloErr), func(t *testing.T) {
			ms, rt, alerts, alertsMu, rA, rB, dA1, dA2, _, order := setup(t)
			var lostA atomic.Bool
			lostA.Store(true)
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				if len(reqs) == 2 {
					return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
				}
				if reqs[0].Ref == rB {
					return nil, time.Time{}, status.Error(codes.InvalidArgument, "b bad"), true
				}
				if reqs[0].Ref == rA && lostA.CompareAndSwap(true, false) {
					ms.mu.Lock()
					_, _ = ms.applyCommitLocked(reqs)
					ms.mu.Unlock()
					return nil, time.Time{}, soloErr, true
				}
				return nil, time.Time{}, nil, false
			}
			round(rt)
			if dA1.acked() != 0 || dA2.acked() != 0 {
				t.Fatalf("A acked before suffix commit: %d %d", dA1.acked(), dA2.acked())
			}
			if !rt.held("B").quarantined {
				t.Fatal("B not quarantined")
			}
			round(rt)
			if dA1.acked() != 1 || dA2.acked() != 1 || !slices.Equal(*order, []int{1, 2}) {
				t.Fatalf("A FIFO ack: %d %d order=%v", dA1.acked(), dA2.acked(), *order)
			}
			if rt.held("A").quarantined {
				t.Fatal("A remained quarantined after suffix commit succeeded")
			}
			if ms.leases[rA].lease.Consumed != 30 {
				t.Fatalf("A consumed = %d, want 30", ms.leases[rA].lease.Consumed)
			}
			alertsMu.Lock()
			bCount := 0
			for _, a := range *alerts {
				if strings.HasPrefix(a.subject, "lease=B ") {
					bCount++
				}
			}
			alertsMu.Unlock()
			if bCount != 1 {
				t.Fatalf("B quarantine alert count = %d, want 1", bCount)
			}
		})
	}

	// (3) Plain errInjected lost reply on [A, B] -> 0 solo retries, 0 quarantine, FIFO ack.
	t.Run("plain errInjected lost reply", func(t *testing.T) {
		ms, rt, alerts, alertsMu, rA, _, dA1, dA2, _, order := setup(t)
		var first atomic.Bool
		first.Store(true)
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			if first.CompareAndSwap(true, false) {
				ms.mu.Lock()
				_, _ = ms.applyCommitLocked(reqs)
				ms.mu.Unlock()
				return nil, time.Time{}, errInjected, true
			}
			return nil, time.Time{}, nil, false
		}
		round(rt)
		if len(ms.getCommits()) != 1 {
			t.Fatalf("plain errInjected triggered %d commits, want 1", len(ms.getCommits()))
		}
		alertsMu.Lock()
		if len(*alerts) != 0 {
			t.Fatalf("alerts = %+v, want none", *alerts)
		}
		alertsMu.Unlock()
		round(rt)
		if dA1.acked() != 1 || dA2.acked() != 1 || !slices.Equal(*order, []int{1, 2}) {
			t.Fatalf("FIFO ack: %d %d order=%v", dA1.acked(), dA2.acked(), *order)
		}
		if ms.leases[rA].lease.Consumed != 30 {
			t.Fatalf("A consumed = %d, want 30", ms.leases[rA].lease.Consumed)
		}
	})
}

func TestRedeliveryTimingCancellationAndShutdown(t *testing.T) {
	// (a) Slow-success serial split batches exceeding stall while each call is under deadline.
	t.Run("slow-success multi-batch round does not stall", func(t *testing.T) {
		ms := newMemStore()
		t0 := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		clock := &fakeClock{t: t0}
		ms.now = clock.now
		const nLeases = 6
		const perCall = 20 * time.Millisecond
		const stall = 80 * time.Millisecond
		for i := range nLeases {
			r := store.LeaseRef{Workspace: "ws-ss", LeaseID: fmt.Sprintf("L%d", i)}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		}
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			// Each call finishes in 20ms (< stall=80ms, < deadline=500ms); 6 serial calls = 120ms > stall.
			timer := time.NewTimer(perCall)
			select {
			case <-ctx.Done():
				timer.Stop()
				return nil, time.Time{}, ctx.Err(), true
			case <-timer.C:
			}
			clock.advance(perCall)
			ms.mu.Lock()
			res, ts := ms.applyCommitLocked(reqs)
			ms.mu.Unlock()
			return res, ts, nil, true
		}
		rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) {
			c.CommitEvery = 10 * time.Millisecond
			c.deadline = 500 * time.Millisecond
			c.stall = stall
			c.maxCommitMutations = 50 // force 1 lease per batch
		})
		rt.InitTally(t0.Add(-10 * time.Second))
		ackedCh := make(chan string, nLeases)
		var ds []*lapsingDelivery
		var wantBatches [][]string
		for i := range nLeases {
			id := fmt.Sprintf("L%d", i)
			wantBatches = append(wantBatches, []string{id})
			rec := settle(1, "a", 1, 0)
			rec.Lease = id
			b, _ := record.Encode(rec)
			d := &lapsingDelivery{msgID: id, lease: id, data: b, at: t0, onAck: func() { ackedCh <- id }}
			ds = append(ds, d)
			// Pre-apply synchronously before Run so all 6 leases execute in the same first round.
			rt.handle(context.Background(), d)
		}
		src := newRedeliveringSource()
		ctx, cancel := context.WithCancel(context.Background())
		done := make(chan error, 1)
		wallStart := time.Now()
		go func() { done <- rt.Run(ctx, src) }()
		seenAcks := map[string]bool{}
		within(t, 5*time.Second, "all acks", func() {
			for range nLeases {
				id := <-ackedCh
				seenAcks[id] = true
			}
		})
		wallElapsed := time.Since(wallStart)
		cancel()
		var err error
		within(t, 5*time.Second, "Run exit", func() { err = <-done })
		if err != nil {
			t.Fatalf("Run returned %v, want nil (no ErrCommitStalled)", err)
		}
		if wallElapsed < stall {
			t.Fatalf("wallElapsed = %v < stall %v; watchdog was not spanned", wallElapsed, stall)
		}
		if len(seenAcks) != nLeases {
			t.Fatalf("distinct acked leases = %v, want %d", seenAcks, nLeases)
		}
		for i, d := range ds {
			if d.acked.Load() != 1 {
				t.Fatalf("delivery %d acked %d, want 1", i, d.acked.Load())
			}
		}
		if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, wantBatches) {
			t.Fatalf("commits = %v, want %v", got, wantBatches)
		}
		tl := rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, false)
		if tl.Attempts != nLeases || tl.Successes != nLeases || tl.Failures != 0 || tl.Skipped != 0 ||
			tl.MaxBatch != 1 || tl.MaxRoundMs != (nLeases*perCall).Milliseconds() {
			t.Fatalf("slow-success tally = %+v", tl)
		}
	})

	// (b) Deterministic repeated lapses with concurrent fresh deliveries (same & second Runtime).
	t.Run("repeated lapses and fresh deliveries no double booking", func(t *testing.T) {
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-redel", LeaseID: "L-redel"}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		clock := &fakeClock{t: start}
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		src := newRedeliveringSource()
		enc := func(seq int64, auth string, charge int64) []byte {
			rec := settle(seq, auth, charge, 0)
			rec.Lease = r.LeaseID
			b, _ := record.Encode(rec)
			return b
		}
		b1 := enc(1, "a1", 10)
		b2 := enc(2, "a2", 20)
		d1 := src.send("m1", r.LeaseID, b1, start)
		d1b := src.lapse("m1")
		d2 := src.send("m2", r.LeaseID, b2, start)
		// Deliver synchronously into handle (deterministic, zero sleeps).
		rt.handle(context.Background(), d1)
		rt.handle(context.Background(), d1b)
		rt.handle(context.Background(), d2)
		cnt, byt, _ := rt.PendingSnapshot(clock.now())
		if cnt != 3 || byt != int64(len(b1)*2+len(b2)) {
			t.Fatalf("pending = (%d, %d), want (3, %d)", cnt, byt, len(b1)*2+len(b2))
		}
		round(rt)
		cnt, byt, _ = rt.PendingSnapshot(clock.now())
		if cnt != 0 || byt != 0 {
			t.Fatalf("pending after commit = (%d, %d), want (0, 0)", cnt, byt)
		}
		if d1.lateAcks.Load() != 1 || d1b.acked.Load() != 1 || d2.acked.Load() != 1 {
			t.Fatalf("ack counts: d1.late=%d d1b=%d d2=%d", d1.lateAcks.Load(), d1b.acked.Load(), d2.acked.Load())
		}
		// Second Runtime receives redelivery of m1 and fresh m3.
		rt2, _, _ := newOfflineRuntime(t, ms, clock)
		d1c := src.lapse("m1")
		d3 := src.send("m3", r.LeaseID, enc(3, "a3", 30), start)
		rt2.handle(context.Background(), d1c)
		rt2.handle(context.Background(), d3)
		round(rt2)
		if ms.leases[r].lease.Consumed != 60 {
			t.Fatalf("consumed = %d, want 60 (no double booking)", ms.leases[r].lease.Consumed)
		}
	})

	// (c) Preceding-preflush fallback timing fixture (S28, S42) + slow-then-fast round.
	t.Run("preceding-preflush fallback timing and max_round_ms", func(t *testing.T) {
		t0 := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		clock := &fakeClock{t: t0}
		ms := newMemStore()
		ms.now = clock.now
		for _, id := range []string{"A", "B", "W"} {
			ms.addLease(store.Lease{Ref: store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}, State: "open", Allocation: 1000, Granted: 1000})
		}
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		rt.InitTally(clock.now())
		for _, id := range []string{"A", "B", "W"} {
			handleAll(rt, on(t, store.LeaseRef{Workspace: "ws-" + id, LeaseID: id}, refund(1, "x")))
		}
		// Quarantine W so [A, B] must preflush before W.
		hW := rt.held("W")
		hW.mu.Lock()
		hW.quarantined = true
		hW.mu.Unlock()

		var commitStep atomic.Int32
		inPreflush := make(chan struct{})
		releasePreflush := make(chan struct{})
		handleEntered := make(chan struct{})
		handleDone := make(chan struct{})
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			step := commitStep.Add(1)
			clock.advance(5 * time.Millisecond)
			if step == 1 { // [A, B] primary preflush while W.mu is held
				close(inPreflush)
				<-releasePreflush
				return nil, time.Time{}, status.Error(codes.InvalidArgument, "preflush"), true
			}
			ms.mu.Lock()
			res, ts := ms.applyCommitLocked(reqs)
			ms.mu.Unlock()
			return res, ts, nil, true
		}

		roundDone := make(chan struct{})
		go func() {
			rt.round(context.Background())
			close(roundDone)
		}()
		within(t, 5*time.Second, "enter preflush", func() { <-inPreflush })
		// Start concurrent handle on W while W.mu is held by commitAll.
		go func() {
			close(handleEntered)
			rt.handle(context.Background(), on(t, store.LeaseRef{Workspace: "ws-W", LeaseID: "W"}, refund(2, "y")))
			close(handleDone)
		}()
		within(t, 5*time.Second, "handleEntered", func() { <-handleEntered })
		waitForMutexWaiter(t, "(*Runtime).handle", handleDone, "handle on W during preflush")
		// Advance clock while W.mu is held and check non-destructive PendingSnapshot.
		clock.advance(12 * time.Millisecond)
		_, _, ageMs := rt.PendingSnapshot(clock.now())
		if ageMs <= 0 {
			t.Fatalf("expected oldestAgeMs > 0 while blocked, got %d", ageMs)
		}
		select {
		case <-handleDone:
			t.Fatal("handle returned while W.mu held during preflush")
		default:
		}
		close(releasePreflush)
		within(t, 5*time.Second, "roundDone", func() { <-roundDone })
		within(t, 5*time.Second, "handleDone", func() { <-handleDone })
		rt.workers.Wait()

		tl := rt.TakeTally(time.Date(2026, 12, 16, 1, 6, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 6, 20, 0, time.UTC), 50, false)
		if tl.Rounds != 1 || tl.Attempts != 4 || tl.Failures != 1 || tl.Successes != 3 || tl.Skipped != 0 ||
			tl.MaxBatch != 2 || tl.MaxBatchMs <= 0 || tl.MaxRoundMs < tl.MaxBatchMs {
			t.Fatalf("preflush tally = %+v", tl)
		}

		// Slow round (20ms) followed by faster round (1ms) in same minute -> rounds=2, max_round_ms=20.
		t1 := time.Date(2026, 12, 16, 1, 6, 10, 0, time.UTC)
		clock.mu.Lock()
		clock.t = t1
		clock.mu.Unlock()
		var roundDur time.Duration
		ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			clock.advance(roundDur)
			return nil, time.Time{}, nil, false
		}
		roundDur = 20 * time.Millisecond
		handleAll(rt, on(t, store.LeaseRef{Workspace: "ws-A", LeaseID: "A"}, refund(2, "r2")))
		rt.round(context.Background())
		roundDur = 1 * time.Millisecond
		handleAll(rt, on(t, store.LeaseRef{Workspace: "ws-A", LeaseID: "A"}, refund(3, "r3")))
		rt.round(context.Background())
		tl2 := rt.TakeTally(time.Date(2026, 12, 16, 1, 7, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 7, 20, 0, time.UTC), 60, true)
		if tl2.Rounds != 2 || tl2.MaxRoundMs != 20 {
			t.Fatalf("slow-then-fast tally = %+v, want Rounds=2 MaxRoundMs=20", tl2)
		}
	})

	// (d) Cancellation invariants, queued-handler gap, and beforeRecover spawn gate (S34).
	t.Run("cancellation invariants", func(t *testing.T) {
		t0 := time.Date(2026, 12, 16, 1, 5, 10, 0, time.UTC)
		rA := store.LeaseRef{Workspace: "ws-A", LeaseID: "A"}
		rB := store.LeaseRef{Workspace: "ws-B", LeaseID: "B"}
		rC := store.LeaseRef{Workspace: "ws-C", LeaseID: "C"}
		refB, refM := measureOpenLease(t, rA, refund(1, "r"))
		refBB, refBM := measureOpenLease(t, rB, refund(1, "r"))
		setB, setM := measureOpenLease(t, rB, settle(1, "s", 1, 0))
		setCB, setCM := measureOpenLease(t, rC, settle(1, "s", 1, 0))
		if refB != refBB || refM != refBM {
			t.Fatalf("refund cost mismatch: A=(%d,%d) B=(%d,%d)", refB, refM, refBB, refBM)
		}

		for _, mode := range []string{"byte_preflush", "mut_preflush", "oversize_preflush", "solo_fallback", "trailing"} {
			t.Run(mode, func(t *testing.T) {
				clock := &fakeClock{t: t0}
				ms := newMemStore()
				ms.now = clock.now
				for _, r := range []store.LeaseRef{rA, rB, rC} {
					ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				}
				capB, capM := store.MaxCommitBytes, store.MaxCommitMutations
				switch mode {
				case "byte_preflush":
					capB = refB
					if 2*refB <= capB || 3*refM > capM {
						t.Fatalf("byte_preflush precondition failed")
					}
				case "mut_preflush":
					capM = refM
					if 2*refB+setCB > capB || 2*refM <= capM || setCM <= capM {
						t.Fatalf("mut_preflush precondition failed")
					}
				case "oversize_preflush":
					capM = refM
					if refB+setB > capB || setM <= capM {
						t.Fatalf("oversize_preflush precondition failed")
					}
				}
				var recoverCalled atomic.Bool
				rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
					c.maxCommitBytes = capB
					c.maxCommitMutations = capM
					c.beforeRecover = func() { recoverCalled.Store(true) }
				})
				recFor := func(id string) record.Record {
					if (mode == "mut_preflush" && id == "C") || (mode == "oversize_preflush" && id == "B") {
						return settle(1, "s", 1, 0)
					}
					return refund(1, "r")
				}
				var ds []*fakeDelivery
				for _, r := range []store.LeaseRef{rA, rB, rC} {
					d := on(t, r, recFor(r.LeaseID))
					ds = append(ds, d)
					handleAll(rt, d)
				}
				if mode == "solo_fallback" {
					hC := rt.held("C")
					hC.mu.Lock()
					hC.quarantined = true
					hC.mu.Unlock()
				}
				loadsBefore := ms.getLoadCalls()
				ctx, cancel := context.WithCancel(context.Background())
				if mode == "trailing" {
					cancel()
					hA, hB := rt.held("A"), rt.held("B")
					hA.mu.Lock()
					hB.mu.Lock()
					inv := rt.commit(ctx, []*held{hA, hB}, []store.CommitRequest{hA.lease.Request(), hB.lease.Request()})
					aNil, bNil := hA.lease == nil, hB.lease == nil
					hA.mu.Unlock()
					hB.mu.Unlock()
					rt.workers.Wait()
					if inv != 0 || len(ms.getCommits()) != 0 || !aNil || !bNil || !slices.Equal(acks(ds...), []int{0, 0, 0}) {
						t.Fatalf("trailing: inv=%d calls=%d nil=[%v %v] acks=%v",
							inv, len(ms.getCommits()), aNil, bNil, acks(ds...))
					}
					if recoverCalled.Load() || ms.getLoadCalls() != loadsBefore {
						t.Fatalf("trailing spawned recovery: called=%v loads=%d->%d", recoverCalled.Load(), loadsBefore, ms.getLoadCalls())
					}
					tl := rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, true)
					if tl.Attempts != 1 || tl.Skipped != 1 || tl.Successes != 0 || tl.Failures != 0 {
						t.Fatalf("trailing tally = %+v", tl)
					}
					return
				}
				var calls int
				ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
					calls++
					if mode == "solo_fallback" {
						if calls == 1 {
							return nil, time.Time{}, status.Error(codes.InvalidArgument, "primary"), true
						}
						cancel() // cancel during first solo fallback; second solo must be skipped
						return nil, time.Time{}, status.Error(codes.Unavailable, "solo1"), true
					}
					cancel()
					return nil, time.Time{}, nil, false
				}
				rt.commitAll(ctx)
				rt.workers.Wait()
				if recoverCalled.Load() || ms.getLoadCalls() != loadsBefore {
					t.Fatalf("%s spawned recovery: called=%v loads=%d->%d", mode, recoverCalled.Load(), loadsBefore, ms.getLoadCalls())
				}
				tl := rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, true)
				rt.tallyMu.Lock()
				streak := rt.failStreak
				rt.tallyMu.Unlock()
				if mode == "solo_fallback" {
					if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"A", "B"}, {"A"}}) {
						t.Fatalf("solo_fallback calls = %v, want [[A B] [A]]", got)
					}
					if !slices.Equal(acks(ds...), []int{0, 0, 0}) {
						t.Fatalf("solo_fallback acks = %v, want [0 0 0]", acks(ds...))
					}
					if tl.Attempts != 3 || tl.Failures != 2 || tl.Skipped != 1 || tl.Successes != 0 || streak != 0 ||
						!reflect.DeepEqual(tl.FailureClasses, map[string]int64{"InvalidArgument": 1, "Unavailable": 1}) {
						t.Fatalf("solo_fallback tally = %+v streak=%d", tl, streak)
					}
					for _, id := range []string{"A", "B"} {
						if rt.held(id).lease != nil {
							t.Fatalf("solo_fallback %s lease not dropped", id)
						}
					}
				} else {
					if got := batchLeaseIDs(ms.getCommits()); !reflect.DeepEqual(got, [][]string{{"A"}}) {
						t.Fatalf("%s calls = %v, want [[A]]", mode, got)
					}
					if !slices.Equal(acks(ds...), []int{1, 0, 0}) {
						t.Fatalf("%s acks = %v, want [1 0 0]", mode, acks(ds...))
					}
					if tl.Attempts != 1 || tl.Successes != 1 || tl.Failures != 0 || tl.Skipped != 0 || streak != 0 {
						t.Fatalf("%s tally = %+v streak=%d", mode, tl, streak)
					}
					if rt.held("A").lease == nil {
						t.Fatalf("%s committed A lease unexpectedly nil", mode)
					}
				}
				alertsMu.Lock()
				for _, a := range *alerts {
					if a.what == AlertCommitTooLarge || a.what == AlertLeaseQuarantined {
						t.Fatalf("%s unexpected alert: %+v", mode, a)
					}
				}
				alertsMu.Unlock()
				for _, id := range []string{"A", "B", "C"} {
					h := rt.held(id)
					if !h.mu.TryLock() {
						t.Fatalf("%s mutex left locked", id)
					}
					if h.recovering || h.paused || h.drainPaused {
						t.Fatalf("%s flags: recovering=%v paused=%v drainPaused=%v", id, h.recovering, h.paused, h.drainPaused)
					}
					h.mu.Unlock()
				}
			})
		}

		// Queued-handler gap fixture: (1) dirty, (2) clean, (3) cancel after dirty commit before StopForGap.
		for _, gmode := range []string{"dirty", "clean", "after_commit"} {
			t.Run("gap/"+gmode, func(t *testing.T) {
				clock := &fakeClock{t: t0}
				ms := newMemStore()
				ms.now = clock.now
				r := store.LeaseRef{Workspace: "ws-g", LeaseID: "LG"}
				ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
				rt, alerts, alertsMu := newOfflineRuntime(t, ms, clock, func(c *Config) {
					c.maxCommitMutations = 10 // dirty lease would be oversized if alertOversize fired
				})
				var d1 *fakeDelivery
				if gmode == "dirty" || gmode == "after_commit" {
					d1 = on(t, r, refund(1, "a1"))
					handleAll(rt, d1)
				} else {
					handleAll(rt, on(t, r, refund(1, "a1")))
					round(rt)
					rt.TakeTally(minuteEnd(t0), t0.Add(time.Minute), 60, false)
					clock.advance(time.Minute)
					alertsMu.Lock()
					*alerts = nil
					alertsMu.Unlock()
				}
				dGap := on(t, r, refund(3, "a3"))
				ctx, cancel := context.WithCancel(context.Background())
				if gmode == "after_commit" {
					ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
						ms.mu.Lock()
						res, ts := ms.applyCommitLocked(reqs)
						ms.mu.Unlock()
						cancel()
						return res, ts, nil, true
					}
					rt.handle(ctx, dGap)
					if d1.acked() != 1 || dGap.acked() != 0 || ms.getStopForGapCalls() != 0 || rt.held(r.LeaseID).lease != nil {
						t.Fatalf("after_commit: d1=%d dGap=%d stopForGap=%d lease=%v",
							d1.acked(), dGap.acked(), ms.getStopForGapCalls(), rt.held(r.LeaseID).lease)
					}
					tl := rt.TakeTally(minuteEnd(clock.now()), clock.now().Add(time.Minute), 60, true)
					if tl.Attempts != 1 || tl.Successes != 1 || tl.Skipped != 0 {
						t.Fatalf("after_commit tally = %+v", tl)
					}
					alertsMu.Lock()
					if slices.ContainsFunc(*alerts, func(a alertEntry) bool { return a.what == AlertGap }) {
						t.Fatalf("after_commit emitted AlertGap: %+v", *alerts)
					}
					alertsMu.Unlock()
					return
				}
				// Start handler while ctx is live, wait until it is actually blocked on h.mu, then cancel.
				h := rt.held(r.LeaseID)
				h.mu.Lock()
				done := make(chan struct{})
				go func() {
					rt.handle(ctx, dGap)
					close(done)
				}()
				waitForMutexWaiter(t, "(*Runtime).handle", done, "queued gap handle")
				cancel()
				h.mu.Unlock()
				within(t, 5*time.Second, "gap handle", func() { <-done })
				if !h.mu.TryLock() {
					t.Fatalf("%s left h.mu locked", gmode)
				}
				leaseNil, recov, paused := h.lease == nil, h.recovering, h.paused
				h.mu.Unlock()
				if ms.getStopForGapCalls() != 0 || !leaseNil || recov || paused || dGap.acked() != 0 {
					t.Fatalf("%s: stopForGap=%d leaseNil=%v recov=%v paused=%v dGap=%d",
						gmode, ms.getStopForGapCalls(), leaseNil, recov, paused, dGap.acked())
				}
				alertsMu.Lock()
				if len(*alerts) != 0 {
					t.Fatalf("%s unexpected alerts: %+v", gmode, *alerts)
				}
				alertsMu.Unlock()
				tl := rt.TakeTally(minuteEnd(clock.now()), clock.now().Add(time.Minute), 60, true)
				if gmode == "dirty" {
					if len(ms.getCommits()) != 0 || d1.acked() != 0 || tl.Attempts != 1 || tl.Skipped != 1 || tl.Failures != 0 || tl.Successes != 0 {
						t.Fatalf("dirty gap: commits=%d d1=%d tl=%+v", len(ms.getCommits()), d1.acked(), tl)
					}
				} else {
					if len(ms.getCommits()) != 1 || tl.Attempts != 0 || tl.Skipped != 0 {
						t.Fatalf("clean gap: commits=%d tl=%+v", len(ms.getCommits()), tl)
					}
				}
			})
		}

		// Cancel between claimRecovery+unlock and rt.recover via beforeRecover hook.
		clockR := &fakeClock{t: t0}
		msR := newMemStore()
		rR := store.LeaseRef{Workspace: "ws-r", LeaseID: "LR"}
		msR.addLease(store.Lease{Ref: rR, State: "open", Allocation: 1000, Granted: 1000})
		msR.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, errInjected, true
		}
		ctxR, cancelR := context.WithCancel(context.Background())
		var hookCalled atomic.Bool
		rtR, _, _ := newOfflineRuntime(t, msR, clockR, func(c *Config) {
			c.beforeRecover = func() {
				hookCalled.Store(true)
				cancelR()
			}
		})
		dR := on(t, rR, refund(1, "a"))
		handleAll(rtR, dR)
		loadsBeforeR := msR.getLoadCalls()
		rtR.commitAll(ctxR)
		rtR.workers.Wait()
		if !hookCalled.Load() {
			t.Fatal("beforeRecover not called")
		}
		if msR.getLoadCalls() != loadsBeforeR {
			t.Fatalf("canceled recover spawned worker: loads %d -> %d", loadsBeforeR, msR.getLoadCalls())
		}
		if dR.acked() != 0 {
			t.Fatalf("uncommitted delivery acked = %d, want 0", dR.acked())
		}
		if cnt, _, _ := rtR.PendingSnapshot(clockR.now()); cnt != 1 {
			t.Fatalf("pending count = %d, want 1", cnt)
		}
		hR := rtR.held(rR.LeaseID)
		if !hR.mu.TryLock() {
			t.Fatal("hR.mu left locked")
		}
		if hR.recovering || hR.paused || hR.drainPaused || hR.capacityPaused.Load() || hR.lease != nil {
			t.Fatalf("hR state after canceled recover: recov=%v paused=%v drain=%v cap=%v lease=%v",
				hR.recovering, hR.paused, hR.drainPaused, hR.capacityPaused.Load(), hR.lease)
		}
		hR.mu.Unlock()
	})

	// (e) Shutdown while paused (owner path; drainPaused covered in TestS1OfflineOpenToDrainingAndPausedEdgeCases).
	t.Run("shutdown while paused", func(t *testing.T) {
		clock := &fakeClock{t: start}
		w1Len := len(encoded(load(t, "open").terminalWinner(settle(1, "a1", 10, 0))))
		w2Len := len(encoded(load(t, "open").terminalWinner(settle(2, "a2", 10, 0))))
		packCap := emptyPackBytes + w1Len + 1
		if emptyPackBytes+w1Len > packCap || emptyPackBytes+w1Len+1+w2Len <= packCap {
			t.Fatalf("packCap precondition: w1=%d w2=%d cap=%d", w1Len, w2Len, packCap)
		}
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-sp", LeaseID: "L-sp"}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) { c.maxPackBytes = packCap })
		src := newRedeliveringSource()
		handled := make(chan string, 4)
		src.onHandled = func(d *lapsingDelivery) { handled <- d.msgID }
		enc := func(seq int64, auth string) []byte {
			rec := settle(seq, auth, 10, 0)
			rec.Lease = r.LeaseID
			b, _ := record.Encode(rec)
			return b
		}
		d1 := src.send("m1", r.LeaseID, enc(1, "a1"), start)
		d2 := src.send("m2", r.LeaseID, enc(2, "a2"), start)
		done := make(chan error, 1)
		go func() { done <- rt.Run(context.Background(), src) }()
		var gotHandled []string
		within(t, 5*time.Second, "both deliveries handled", func() {
			gotHandled = append(gotHandled, <-handled, <-handled)
		})
		if !slices.Equal(gotHandled, []string{"m1", "m2"}) {
			t.Fatalf("handled = %v, want [m1 m2]", gotHandled)
		}
		h := rt.held(r.LeaseID)
		h.mu.Lock()
		if !h.paused || h.drainPaused || !h.capacityPaused.Load() || h.applied != 1 || len(h.pending) != 2 {
			t.Fatalf("owner paused state before shutdown: paused=%v drain=%v cap=%v applied=%d pending=%d",
				h.paused, h.drainPaused, h.capacityPaused.Load(), h.applied, len(h.pending))
		}
		h.mu.Unlock()
		if len(ms.getCommits()) != 0 {
			t.Fatalf("unexpected commit before shutdown: %d", len(ms.getCommits()))
		}
		src.stop()
		within(t, 5*time.Second, "Run shutdown", func() {
			if err := <-done; err != nil {
				t.Errorf("Run: %v", err)
			}
		})
		if d1.acked.Load() != 0 || d2.acked.Load() != 0 || len(ms.getCommits()) != 0 ||
			len(ms.leases[r].packs) != 0 || ms.leases[r].lease.Consumed != 0 {
			t.Fatalf("shutdown side effects: acks=[%d %d] commits=%d packs=%d consumed=%d",
				d1.acked.Load(), d2.acked.Load(), len(ms.getCommits()), len(ms.leases[r].packs), ms.leases[r].lease.Consumed)
		}
		// Fresh Runtime completes on redelivery with zero double booking.
		rt2, _, _ := newOfflineRuntime(t, ms, clock)
		d1b := on(t, r, settle(1, "a1", 10, 0))
		d2b := on(t, r, settle(2, "a2", 10, 0))
		handleAll(rt2, d1b, d2b)
		round(rt2)
		if !slices.Equal(acks(d1b, d2b), []int{1, 1}) || rt2.held(r.LeaseID).paused || ms.leases[r].lease.Consumed != 20 {
			t.Fatalf("recovery after shutdown: acks=%v paused=%v consumed=%d",
				acks(d1b, d2b), rt2.held(r.LeaseID).paused, ms.leases[r].lease.Consumed)
		}
		assertPacksWinners(t, "shutdown paused recovery", ms.leases[r].packs, 1, map[string]string{"a1": "o1", "a2": "o2"})
	})

	// (g) Shutdown flush ordering & FlushTally never blocks on wedged h.mu.
	t.Run("shutdown flush and wedged h.mu", func(t *testing.T) {
		startedAt := time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC)
		clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 10, 10, 0, time.UTC)}
		ms := newMemStore()
		r := store.LeaseRef{Workspace: "ws-fl", LeaseID: "L-fl"}
		ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
		rt, _, _ := newOfflineRuntime(t, ms, clock)
		startupEnd := rt.InitTally(startedAt)
		if !startupEnd.Equal(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)) {
			t.Fatalf("startupEnd = %v", startupEnd)
		}
		rt.TakeTally(startupEnd, time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC), 30, false)
		// Commit finishes at 01:10:50Z; shutdown at 01:11:10Z (01:11:00Z is complete-in-grace, 01:12:00Z partial 10s).
		rt.beginAttempt()
		rt.recordAttempt(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC), attemptRecord{attempts: 1, successes: 1})
		// Lock h.mu permanently to simulate a wedged Store call holding h.mu.
		h := rt.held(r.LeaseID)
		h.mu.Lock()
		defer h.mu.Unlock()
		var flushed []Tally
		within(t, 2*time.Second, "FlushTally while h.mu locked", func() {
			flushed = rt.FlushTally(time.Date(2026, 12, 16, 1, 11, 10, 0, time.UTC), startedAt)
		})
		if len(flushed) != 2 {
			t.Fatalf("flushed len = %d, want 2", len(flushed))
		}
		if flushed[0].WindowEnd != time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC) || flushed[0].PeriodSeconds != 60 || flushed[0].Successes != 1 {
			t.Fatalf("flushed[0] = %+v", flushed[0])
		}
		if flushed[1].WindowEnd != time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC) || flushed[1].PeriodSeconds != 10 {
			t.Fatalf("flushed[1] = %+v", flushed[1])
		}
		// Second FlushTally emits nothing (no duplicates).
		if again := rt.FlushTally(time.Date(2026, 12, 16, 1, 11, 10, 0, time.UTC), startedAt); len(again) != 0 {
			t.Fatalf("second FlushTally = %+v, want empty", again)
		}
	})
}

func TestTallyRotationAndM29M30DecisionBoundaries(t *testing.T) {
	// (f)(1) Several rotations while attempt is suspended (between sink and Commit return, and in afterCommit).
	for _, point := range []string{"after_sink", "after_commit"} {
		t.Run("suspended/"+point, func(t *testing.T) {
			db, s := newFakeAuditorStore(t)
			r := store.LeaseRef{Workspace: "ws-rot", LeaseID: "L-rot"}
			addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
				[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
			cts := time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)
			db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
				return &spannerpb.CommitResponse{
					CommitTimestamp: timestamppb.New(cts),
					CommitStats:     &spannerpb.CommitResponse_CommitStats{MutationCount: 40},
				}, nil
			}
			paused := make(chan struct{})
			resume := make(chan struct{})
			wrap := &funcStore{
				Store: s,
				commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
					res, ts, err := s.Commit(ctx, reqs) // sink already invoked synchronously before returning
					if point == "after_sink" {
						close(paused)
						<-resume
					}
					return res, ts, err
				},
			}
			clock := &fakeClock{t: cts}
			rt, _, _ := newOfflineRuntime(t, wrap, clock, func(c *Config) {
				if point == "after_commit" {
					c.afterCommit = func() {
						close(paused)
						<-resume
					}
				}
			})
			rt.InitTally(time.Date(2026, 12, 16, 1, 9, 30, 0, time.UTC))
			h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, settle(1, "a", 10, 0))
			accountPending(rt, h)
			done := make(chan struct{})
			go func() {
				rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
					func(h *held) int { return h.applied })
				close(done)
			}()
			within(t, 5*time.Second, "paused", func() { <-paused })
			for _, m := range []int{10, 11, 12} {
				end := time.Date(2026, 12, 16, 1, m, 0, 0, time.UTC)
				tl := rt.TakeTally(end, end.Add(20*time.Second), 60, m > 10)
				if tl.Attempts != 0 || tl.Successes != 0 || tl.StatsCallbacks != 0 || tl.InFlight != 1 || tl.LateAttempts != 0 || tl.LateTotal != 0 {
					t.Fatalf("minute %02d while suspended = %+v", m, tl)
				}
			}
			close(resume)
			within(t, 5*time.Second, "done", func() { <-done })
			tl13 := rt.TakeTally(time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 13, 20, 0, time.UTC), 60, true)
			if tl13.Attempts != 1 || tl13.Successes != 1 || tl13.StatsCallbacks != 1 || tl13.CommittedLeases != 1 ||
				tl13.ShapeChargedAccounting != 1 || tl13.InFlight != 0 || tl13.LateAttempts != 1 || tl13.LateTotal != 1 {
				t.Fatalf("tl13 = %+v", tl13)
			}
			tl14 := rt.TakeTally(time.Date(2026, 12, 16, 1, 14, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 14, 20, 0, time.UTC), 60, true)
			if tl14.LateAttempts != 0 || tl14.LateTotal != 1 || tl14.InFlight != 0 {
				t.Fatalf("tl14 = %+v", tl14)
			}
			// Second late attempt yields late_total == 2.
			rt.beginAttempt()
			rt.recordAttempt(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC), attemptRecord{attempts: 1, successes: 1})
			tl15 := rt.TakeTally(time.Date(2026, 12, 16, 1, 15, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 15, 20, 0, time.UTC), 60, true)
			if tl15.LateAttempts != 1 || tl15.LateTotal != 2 {
				t.Fatalf("tl15 = %+v", tl15)
			}
		})
	}

	// (f)(2) InitTally across a minute boundary + within-grace placement + lost reply after sink.
	t.Run("init boundary, within-grace, and lost reply after sink", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-init", LeaseID: "L-init"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		cts := time.Date(2026, 12, 16, 1, 9, 59, 500_000_000, time.UTC)
		db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
			return &spannerpb.CommitResponse{
				CommitTimestamp: timestamppb.New(cts),
				CommitStats:     &spannerpb.CommitResponse_CommitStats{MutationCount: 38},
			}, nil
		}
		var loseReply bool
		wrap := &funcStore{
			Store: s,
			commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				res, ts, err := s.Commit(ctx, reqs) // sink runs
				if loseReply {
					return nil, time.Time{}, errInjected
				}
				return res, ts, err
			},
		}
		startedAt := time.Date(2026, 12, 16, 1, 9, 59, 0, time.UTC)
		clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 10, 5, 0, time.UTC)}
		rt, _, _ := newOfflineRuntime(t, wrap, clock)
		startupEnd := rt.InitTally(startedAt)
		if !startupEnd.Equal(time.Date(2026, 12, 16, 1, 10, 0, 0, time.UTC)) {
			t.Fatalf("startupEnd = %v", startupEnd)
		}
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
		accountPending(rt, h)
		rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
			func(h *held) int { return h.applied })
		// Also commit at 01:10:01Z -> lands in 01:11:00Z.
		cts = time.Date(2026, 12, 16, 1, 10, 1, 0, time.UTC)
		h2, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "b"))
		accountPending(rt, h2)
		rt.runCommit(context.Background(), []*held{h2}, []store.CommitRequest{h2.lease.Request()},
			func(h *held) int { return h.applied })
		// Lost reply after sink invocation -> failures == 1, stats_callbacks == 0.
		loseReply = true
		h3, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "c"))
		accountPending(rt, h3)
		rt.runCommit(context.Background(), []*held{h3}, []store.CommitRequest{h3.lease.Request()},
			func(h *held) int { return h.applied })
		loseReply = false

		tl0 := rt.TakeTally(startupEnd, time.Date(2026, 12, 16, 1, 10, 20, 0, time.UTC),
			min(59, max(0, int64(startupEnd.Sub(startedAt).Seconds()))), false)
		if tl0.PeriodSeconds != 1 || tl0.Successes != 1 || tl0.LateAttempts != 0 || tl0.LateTotal != 0 {
			t.Fatalf("tl0 = %+v", tl0)
		}
		tl1 := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
		if tl1.Successes != 1 || tl1.Failures != 1 || tl1.StatsCallbacks != 1 || tl1.LateTotal != 0 {
			t.Fatalf("tl1 = %+v", tl1)
		}
	})

	// (f)(3) Gate completeness & freeze-time decision-boundary rules.
	t.Run("gate completeness rules", func(t *testing.T) {
		okIn := buildEligibleGateInput(t, nil)
		// Explicitly checks COLLECT_UTC.Truncate(1m) > DECISION_UTC while FREEZE_UTC.Truncate(1m) <= DECISION_UTC.
		if res := evalCanaryGate(okIn); !res.cleared {
			t.Fatalf("expected valid sequence to clear: %v", res.reasons)
		}
		dropIdx := func(lines []string, idx int) []string {
			out := slices.Clone(lines)
			return append(out[:idx], out[idx+1:]...)
		}
		// Missing startup-partial line (index 0).
		bad := okIn
		bad.lines = dropIdx(okIn.lines, 0)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with missing startup-partial line")
		}
		// Missing pre-window line (01:00:00Z, index 1).
		bad = okIn
		bad.lines = dropIdx(okIn.lines, 1)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with missing pre-window line")
		}
		// Missing DECISION_UTC line (last).
		bad = okIn
		bad.lines = dropIdx(okIn.lines, len(okIn.lines)-1)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with missing DECISION_UTC line")
		}
		// Missing line strictly between CUTOFF_UTC (01:11) and DECISION_UTC (01:13).
		bad = okIn
		bad.decisionUTC = time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC)
		bad.collectUTC = time.Date(2026, 12, 16, 1, 14, 0, 0, time.UTC)
		bad.lines = append(dropIdx(okIn.lines, len(okIn.lines)-1),
			Tally{WindowEnd: bad.decisionUTC, PeriodSeconds: 60}.Line())
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with gap between CUTOFF_UTC and DECISION_UTC")
		}
		// Missing FREEZE_UTC.
		bad = okIn
		bad.freezeUTC = time.Time{}
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared without FREEZE_UTC")
		}
		// DECISION_UTC < FREEZE_UTC.Truncate(1m).
		bad = okIn
		bad.freezeUTC = time.Date(2026, 12, 16, 1, 13, 1, 0, time.UTC)
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with DECISION_UTC < FREEZE_UTC.Truncate(1m)")
		}
		// Duplicate window_end.
		bad = okIn
		bad.lines = append(slices.Clone(okIn.lines), okIn.lines[2])
		if evalCanaryGate(bad).cleared {
			t.Fatal("cleared with duplicate window_end")
		}
	})

	// (f)(4) M29: failed attempt or zero-timestamp malformed attempt finishing during cutoff grace (01:11:05Z).
	for _, kind := range []string{"failed", "zero_ts_malformed"} {
		t.Run("M29/"+kind, func(t *testing.T) {
			clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 10, 30, 0, time.UTC)}
			ms := newMemStore()
			r := store.LeaseRef{Workspace: "ws-m29", LeaseID: "L-m29"}
			ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
			ms.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
				clock.mu.Lock()
				clock.t = time.Date(2026, 12, 16, 1, 11, 5, 0, time.UTC) // during 01:11:00Z emission grace
				clock.mu.Unlock()
				if kind == "failed" {
					return nil, time.Time{}, status.Error(codes.Unavailable, "grace fail"), true
				}
				return []store.CommitResult{{Ref: r, NewVersion: 1, State: "open"}}, time.Time{}, nil, true
			}
			rt, _, _ := newOfflineRuntime(t, ms, clock)
			rt.InitTally(time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC))
			h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
			accountPending(rt, h)
			rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
				func(h *held) int { return h.applied })

			tl11 := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
			if tl11.InFlight != 0 || tl11.LateTotal != 0 || tl11.Failures != 0 || tl11.Malformed != 0 {
				t.Fatalf("01:11:00Z cutoff should be clean: %+v", tl11)
			}
			tl12 := rt.TakeTally(time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC),
				time.Date(2026, 12, 16, 1, 12, 20, 0, time.UTC), 60, true)
			if tl12.Failures != 1 || tl12.LateAttempts != 0 || tl12.LateTotal != 0 {
				t.Fatalf("01:12:00Z = %+v", tl12)
			}
			if kind == "zero_ts_malformed" && (tl12.Malformed != 1 || tl12.FailureClasses["malformed"] != 1) {
				t.Fatalf("01:12:00Z malformed = %+v", tl12)
			}
			// Gate holds as incomplete through 01:11:00Z, and holds as failed once 01:12:00Z is collected.
			in := buildEligibleGateInput(t, map[time.Time]Tally{tl11.WindowEnd: tl11, tl12.WindowEnd: tl12})
			inIncomplete := in
			inIncomplete.lines = in.lines[:len(in.lines)-1]
			if res := evalCanaryGate(inIncomplete); res.cleared || !res.hasReason("missing line") {
				t.Fatalf("expected incomplete hold: %+v", res)
			}
			if res := evalCanaryGate(in); res.cleared || !res.hasReason("disqualifying failure") {
				t.Fatalf("expected failed hold: %+v", res)
			}
		})
	}

	// (f)(5) M30: post-cutoff decision-minute suspension, resuming at 01:13:01Z (review nit 1)
	// so COLLECT_UTC = 01:13:00Z precedes in-memory publication as well as summary emission.
	t.Run("M30/post-cutoff decision-minute suspension", func(t *testing.T) {
		db, s := newFakeAuditorStore(t)
		r := store.LeaseRef{Workspace: "ws-m30", LeaseID: "L-m30"}
		addFakeLease(db, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000},
			[]fakeDonorRow{{shard: 0, alloc: 1000}}, 1)
		db.onCommit = func(call int, req *spannerpb.CommitRequest) (*spannerpb.CommitResponse, error) {
			return &spannerpb.CommitResponse{
				CommitTimestamp: timestamppb.New(time.Date(2026, 12, 16, 1, 11, 59, 0, time.UTC)),
				CommitStats:     nil, // StatsPresent == false
			}, nil
		}
		clock := &fakeClock{t: time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC)}
		paused := make(chan struct{})
		resume := make(chan struct{})
		wrap := &funcStore{
			Store: s,
			commit: func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error) {
				res, ts, err := s.Commit(ctx, reqs)
				clock.mu.Lock()
				clock.t = time.Date(2026, 12, 16, 1, 12, 5, 0, time.UTC)
				clock.mu.Unlock()
				return res, ts, err
			},
		}
		rt, _, _ := newOfflineRuntime(t, wrap, clock, func(c *Config) {
			c.afterCommit = func() {
				close(paused)
				<-resume
			}
		})
		rt.InitTally(time.Date(2026, 12, 16, 0, 58, 30, 0, time.UTC))
		tl11 := rt.TakeTally(time.Date(2026, 12, 16, 1, 11, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 11, 20, 0, time.UTC), 60, true)
		if tl11.InFlight != 0 || tl11.LateTotal != 0 || tl11.StatsNil != 0 || tl11.Failures != 0 || tl11.Malformed != 0 {
			t.Fatalf("tl11 = %+v", tl11)
		}

		// Start attempt belonging to decision minute (commitTs=01:11:59Z, returns 01:12:05Z), suspend before publication.
		clock.mu.Lock()
		clock.t = time.Date(2026, 12, 16, 1, 11, 58, 0, time.UTC)
		clock.mu.Unlock()
		h, _ := makeHeldLease(t, r, store.Lease{State: "open", Allocation: 1000, Granted: 1000}, refund(1, "a"))
		accountPending(rt, h)
		done := make(chan struct{})
		go func() {
			rt.runCommit(context.Background(), []*held{h}, []store.CommitRequest{h.lease.Request()},
				func(h *held) int { return h.applied })
			close(done)
		}()
		within(t, 5*time.Second, "paused in afterCommit", func() { <-paused })

		// Emit DECISION_UTC = 01:12:00Z at 01:12:20Z while suspended.
		tl12 := rt.TakeTally(time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 12, 20, 0, time.UTC), 60, true)
		if tl12.InFlight != 1 || tl12.StatsNil != 0 || tl12.LateAttempts != 0 || tl12.LateTotal != 0 {
			t.Fatalf("tl12 = %+v", tl12)
		}
		// At COLLECT_UTC = 01:13:00Z (BEFORE in-memory publication and summary emission), gate holds solely on in_flight == 1.
		in := buildEligibleGateInput(t, map[time.Time]Tally{tl11.WindowEnd: tl11, tl12.WindowEnd: tl12})
		in.freezeUTC = time.Date(2026, 12, 16, 1, 11, 25, 0, time.UTC)
		in.decisionUTC = time.Date(2026, 12, 16, 1, 12, 0, 0, time.UTC)
		in.collectUTC = time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC)
		res := evalCanaryGate(in)
		if res.cleared || len(res.reasons) != 1 || !res.hasReason("DECISION_UTC in_flight > 0") {
			t.Fatalf("at 01:13:00Z expected sole hold on in_flight, got %+v", res)
		}

		// Resume at 01:13:01Z (review nit 1) so recordAttempt routes into 01:13:00Z.
		clock.mu.Lock()
		clock.t = time.Date(2026, 12, 16, 1, 13, 1, 0, time.UTC)
		clock.mu.Unlock()
		close(resume)
		within(t, 5*time.Second, "attempt completed", func() { <-done })

		tl13 := rt.TakeTally(time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC),
			time.Date(2026, 12, 16, 1, 13, 20, 0, time.UTC), 60, true)
		if tl13.InFlight != 0 || tl13.StatsNil != 1 || tl13.LateAttempts != 1 || tl13.LateTotal != 1 {
			t.Fatalf("tl13 = %+v", tl13)
		}
		in2 := in
		in2.priorDecUTC = in.decisionUTC
		in2.decisionUTC = time.Date(2026, 12, 16, 1, 13, 0, 0, time.UTC)
		in2.freezeUTC = time.Date(2026, 12, 16, 1, 13, 5, 0, time.UTC)
		in2.collectUTC = time.Date(2026, 12, 16, 1, 14, 0, 0, time.UTC)
		in2.lines = append(slices.Clone(in.lines), tl13.Line())
		res2 := evalCanaryGate(in2)
		if res2.cleared || !res2.hasReason("stats_nil") || !res2.hasReason("late_total > 0") {
			t.Fatalf("at 01:14:00Z expected hold on stats_nil and late_total, got %+v", res2)
		}
	})
}

func TestS1SplitDifferentialEmulator(t *testing.T) {
	runScenario := func(t *testing.T, split bool) (store.Loaded, map[string]string) {
		t.Helper()
		f := newRuntimeFixture(t)
		ctx := context.Background()
		var opts []func(*Config)
		if split {
			w1Len := len(encoded(load(t, "open").terminalWinner(settle(1, "a1", 10, 0))))
			opts = append(opts, func(c *Config) {
				c.maxPackBytes = emptyPackBytes + w1Len + 1
				c.maxCommitMutations = 5000 // splits multiple return checkpoints / DropChunks fence tick
			})
		}
		rt := f.runtime(opts...)
		hh := []record.HeldHold{{Auth: "h-chunk", Estimate: 10, Deadline: deadline, Boot: boot}}
		recs := []record.Record{
			hb(1, "a1", 1, 10),
			settle(2, "a1", 40, 0),
			settle(3, "a2", 0, 0),
			settle(4, "a3", 30, 15),
			ckpt(5, record.CheckpointOf{Consumed: 70, Return: 20, KeyStatus: 7}),
			ckpt(6, record.CheckpointOf{Consumed: 70, Return: 15, KeyStatus: 7}),
			chunkRec(7, hh...),
		}
		ds := make([]*fakeDelivery, len(recs))
		for i, r := range recs {
			ds[i] = on(t, f.ref, r)
			rt.handle(ctx, ds[i])
		}
		// Flush prefix, simulate process restart before suffix completes when split.
		round(rt)
		if split {
			rt = f.runtime(opts...)
			for _, d := range ds {
				if d.acked() == 0 {
					rt.handle(ctx, on(t, f.ref, func() record.Record {
						r, _ := record.Decode(d.data)
						return r
					}()))
				}
			}
			for range 10 {
				round(rt)
			}
		}
		if ok, _, err := f.s.OwnerMarkDraining(ctx, grantee, f.ref); err != nil || !ok {
			t.Fatalf("OwnerMarkDraining: %v %v", ok, err)
		}
		row, _, err := f.s.ReadLease(ctx, f.ref)
		if err != nil {
			t.Fatal(err)
		}
		// Item 7: pre-fence tick -> Drained -> owner terminal Behind -> LoadWinners -> Applied/Full.
		rt.handle(ctx, on(t, f.ref, tick(1, row.FenceTime.Time.Add(time.Second))))
		rt.handle(ctx, on(t, f.ref, settle(8, "a4", 12, 15)))
		// Split fence tick with DropChunks (chunk 7 stored).
		rt.handle(ctx, on(t, f.ref, tick(2, row.FenceTime.Time.Add(3*time.Second))))
		for range 10 {
			round(rt)
		}
		// Append drain rows including duplicate of a4 and two distinct drain rows.
		for _, dt := range []store.DrainTerminal{
			{Ref: f.ref, AuthorizationID: "a4", RecordID: "dup-a4", Kind: "settle", Charge: 99, Estimate: 100, Digest: sum("dup"), Money: []byte(`{}`), Cause: "past_cutoff"},
			{Ref: f.ref, AuthorizationID: "d1", RecordID: "dr-1", Kind: "settle", Charge: 7, Estimate: 10, Digest: sum("dr1"), Money: []byte(`{}`), Cause: "past_cutoff"},
			{Ref: f.ref, AuthorizationID: "d2", RecordID: "dr-2", Kind: "refund", Charge: 0, Estimate: 10, Money: []byte(`{}`), Cause: "unreachable"},
		} {
			if got, err := f.s.Append(ctx, dt); err != nil || got.Refused != "" {
				t.Fatalf("Append %s: %+v %v", dt.RecordID, got, err)
			}
		}
		// Deliver ticks until drain suffix drains; verify skipped persisted tick + next tick progress.
		tickNo := int64(3)
		for range 6 {
			rt.handle(ctx, on(t, f.ref, tick(tickNo, row.FenceTime.Time.Add(time.Duration(tickNo+2)*time.Second))))
			round(rt)
			tickNo++
		}
		if probs, err := f.s.CheckWinners(ctx, f.ref.Workspace); err != nil || len(probs) != 0 {
			t.Fatalf("CheckWinners(split=%v): %v %v", split, probs, err)
		}
		ld := f.loaded()
		won := map[string]string{}
		for _, p := range ld.Packs {
			for _, w := range p.Winners {
				won[w.AuthorizationID] = w.RecordID
			}
		}
		return ld, won
	}

	unsplit, wonUnsplit := runScenario(t, false)
	split, wonSplit := runScenario(t, true)
	if !reflect.DeepEqual(wonSplit, wonUnsplit) {
		t.Fatalf("winners differ: split=%v unsplit=%v", wonSplit, wonUnsplit)
	}
	if split.Lease.Consumed != unsplit.Lease.Consumed || split.Lease.Returned != unsplit.Lease.Returned ||
		split.Lease.ShortfallTotal != unsplit.Lease.ShortfallTotal || split.Lease.Allocation != unsplit.Lease.Allocation ||
		split.Lease.FaultUsage != unsplit.Lease.FaultUsage || split.Lease.AppliedSeq != unsplit.Lease.AppliedSeq ||
		len(split.Chunks) != 0 {
		t.Fatalf("accounting differs: split=%+v (chunks=%d) unsplit=%+v", split.Lease, len(split.Chunks), unsplit.Lease)
	}

	// Emulator lost-reply with flaky.commitErr = InvalidArgument and paused suffix.
	f := newRuntimeFixture(t)
	refB := f.grant()
	w1Len := len(encoded(load(t, "open").terminalWinner(settle(1, "a1", 10, 0))))
	rt := f.runtime(func(c *Config) { c.maxPackBytes = emptyPackBytes + w1Len + 1 })
	d1 := on(t, f.ref, settle(1, "a1", 10, 0))
	d2 := on(t, f.ref, settle(2, "a2", 20, 0))
	dB := on(t, refB, settle(1, "b1", 5, 0))
	handleAll(rt, d1, d2, dB)
	f.store.mu.Lock()
	f.store.lostCommits = 1
	f.store.commitErr = status.Error(codes.InvalidArgument, "injected")
	f.store.mu.Unlock()
	round(rt)
	if d1.acked() != 0 || d2.acked() != 0 {
		t.Fatalf("emulator lost reply acked early: %d %d", d1.acked(), d2.acked())
	}
	round(rt)
	if d1.acked() != 1 || d2.acked() != 1 {
		t.Fatalf("emulator lost reply suffix not acked: %d %d", d1.acked(), d2.acked())
	}
	if probs, err := f.s.CheckWinners(context.Background(), f.ref.Workspace); err != nil || len(probs) != 0 {
		t.Fatalf("CheckWinners after lost reply: %v %v", probs, err)
	}
}

func TestS1OfflineOpenToDrainingAndPausedEdgeCases(t *testing.T) {
	clock := &fakeClock{t: start}
	// Item 7: open almost-full lease -> pre-fence tick Behind -> Drained ->
	// owner terminal Behind -> LoadWinners -> retry returns Full with zero mutation.
	ms := newMemStore()
	r := store.LeaseRef{Workspace: "ws-i7", LeaseID: "L-i7"}
	ms.addLease(store.Lease{Ref: r, State: "open", Allocation: 1000, Granted: 1000})
	w1Len := len(encoded(load(t, "open").terminalWinner(settle(1, "a1", 10, 0))))
	packCap := emptyPackBytes + w1Len + 1
	rt, _, _ := newOfflineRuntime(t, ms, clock, func(c *Config) { c.maxPackBytes = packCap })
	d1 := on(t, r, settle(1, "a1", 10, 0))
	handleAll(rt, d1)
	// Lease transitions to draining in Spanner with an existing fence.
	ms.mu.Lock()
	ms.leases[r].lease.State = "draining"
	ms.leases[r].lease.FenceTime = spanner.NullTime{Time: fence, Valid: true}
	ms.mu.Unlock()
	// Pre-fence tick (TickAt < fence + skew) triggers ReadLease -> Drained (sKnown=false, winnersLoaded=false).
	dTick := on(t, r, tick(1, fence.Add(time.Second)))
	handleAll(rt, dTick)
	h := rt.held(r.LeaseID)
	h.mu.Lock()
	if !h.lease.draining || h.lease.sKnown || h.lease.winnersLoaded {
		t.Fatalf("after pre-fence tick: draining=%v sKnown=%v winnersLoaded=%v",
			h.lease.draining, h.lease.sKnown, h.lease.winnersLoaded)
	}
	snap := cloneLease(h.lease)
	h.mu.Unlock()
	// Owner terminal returns Behind -> LoadWinners -> retry returns Full with zero mutation and no commit rejection.
	d2 := on(t, r, settle(2, "a2", 20, 0))
	handleAll(rt, d2)
	ms.mu.Lock()
	lwCalls := ms.loadWinnersCalls
	ms.mu.Unlock()
	if lwCalls != 1 {
		t.Fatalf("loadWinnersCalls = %d, want 1", lwCalls)
	}
	h.mu.Lock()
	if !h.paused || !h.lease.winnersLoaded || h.applied != 2 || h.lease.applied != 1 {
		t.Fatalf("after Full on item 7: paused=%v winnersLoaded=%v h.applied=%d lease.applied=%d",
			h.paused, h.lease.winnersLoaded, h.applied, h.lease.applied)
	}
	snap.winnersLoaded = true
	assertLeaseUnchanged(t, "item 7 Full", snap, h.lease)
	h.mu.Unlock()

	// New owner records and ticks arriving while paused cause no false gap and no premature drain.
	d3 := on(t, r, settle(3, "a3", 5, 0))
	dTick2 := on(t, r, tick(2, fence.Add(3*time.Second)))
	handleAll(rt, d3, dTick2)
	ms.mu.Lock()
	rdCalls := ms.readDrainCalls
	sfgCalls := ms.stopForGapCalls
	ms.mu.Unlock()
	if rdCalls != 0 || sfgCalls != 0 {
		t.Fatalf("while paused: readDrain=%d stopForGap=%d, want 0/0", rdCalls, sfgCalls)
	}
	for range 5 {
		round(rt)
	}
	if d1.acked() != 1 || dTick.acked() != 1 || d2.acked() != 1 || d3.acked() != 1 || dTick2.acked() != 1 {
		t.Fatalf("acks = %v", acks(d1, dTick, d2, d3, dTick2))
	}
	ms.mu.Lock()
	if ms.leases[r].lease.Consumed != 35 || !ms.leases[r].lease.BoundarySeq.Valid || ms.leases[r].lease.BoundarySeq.Int64 != 3 {
		t.Fatalf("final lease = %+v", ms.leases[r].lease)
	}
	ms.mu.Unlock()

	// Shutdown while drainPaused + equal commit_ts straddling commits with duplicates across the split.
	msD := newMemStore()
	rD := store.LeaseRef{Workspace: "ws-eq", LeaseID: "L-eq"}
	eqTS := fence.Add(3 * time.Second)
	msD.addLease(store.Lease{
		Ref: rD, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	eqR1 := store.DrainRow{AuthorizationID: "x1", RecordID: "r1", Kind: "settle", Charge: 10, Estimate: 10, Digest: sum("r1"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	eqR2 := store.DrainRow{AuthorizationID: "x2", RecordID: "r2", Kind: "settle", Charge: 20, Estimate: 10, Digest: sum("r2"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	eqR3Dup := store.DrainRow{AuthorizationID: "x1", RecordID: "r3-dup-x1", Kind: "settle", Charge: 50, Estimate: 10, Digest: sum("r1d"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	eqR4Dup := store.DrainRow{AuthorizationID: "x2", RecordID: "r4-dup-x2", Kind: "settle", Charge: 70, Estimate: 10, Digest: sum("r2d"), Money: []byte(`{}`), Cause: "c", CommitTS: eqTS}
	msD.addDrain(rD, eqR1, eqR2, eqR3Dup, eqR4Dup)
	// Confirm fake ReadDrainSince uses strict commit_ts > cursor and (commit_ts, record_id) order.
	if rowsEq, _, err := msD.ReadDrainSince(context.Background(), rD, eqTS); err != nil || len(rowsEq) != 0 {
		t.Fatalf("ReadDrainSince(eqTS) = (%d rows, %v), want 0 rows (strict > cursor)", len(rowsEq), err)
	}
	msD.mu.Lock()
	msD.readDrainCalls = 0
	msD.mu.Unlock()
	eqW1Len := len(encoded(load(t, "draining").drainWinner(eqR1)))
	eqW2Len := len(encoded(load(t, "draining").drainWinner(eqR2)))
	drainPackCap := emptyPackBytes + eqW1Len + 1
	if emptyPackBytes+eqW1Len > drainPackCap || emptyPackBytes+eqW1Len+1+eqW2Len <= drainPackCap || emptyPackBytes+eqW2Len > drainPackCap {
		t.Fatalf("drainPackCap precondition: w1=%d w2=%d cap=%d", eqW1Len, eqW2Len, drainPackCap)
	}
	rtD, _, _ := newOfflineRuntime(t, msD, clock, func(c *Config) { c.maxPackBytes = drainPackCap })
	srcD := newRedeliveringSource()
	handledD := make(chan string, 4)
	srcD.onHandled = func(d *lapsingDelivery) { handledD <- d.msgID }
	tb, _ := record.Encode(record.Record{Version: record.Version, Lease: rD.LeaseID, Kind: record.Tick, TickNumber: 1, TickAt: eqTS})
	td1 := srcD.send("t1", rD.LeaseID, tb, start)
	doneD := make(chan error, 1)
	go func() { doneD <- rtD.Run(context.Background(), srcD) }()
	within(t, 5*time.Second, "drainPaused tick handled", func() {
		if id := <-handledD; id != "t1" {
			t.Errorf("handled %q, want t1", id)
		}
	})
	hD := rtD.held(rD.LeaseID)
	hD.mu.Lock()
	if !hD.drainPaused || !hD.capacityPaused.Load() || hD.paused || !hD.cursor.IsZero() || hD.applied != 1 {
		t.Fatalf("drainPaused state before shutdown: drain=%v cap=%v owner=%v cursor=%v applied=%d",
			hD.drainPaused, hD.capacityPaused.Load(), hD.paused, hD.cursor, hD.applied)
	}
	hD.mu.Unlock()
	if msD.getReadDrainCalls() != 1 || len(msD.getCommits()) != 0 {
		t.Fatalf("before shutdown: reads=%d commits=%d", msD.getReadDrainCalls(), len(msD.getCommits()))
	}
	srcD.stop()
	within(t, 5*time.Second, "drainPaused shutdown", func() {
		if err := <-doneD; err != nil {
			t.Errorf("Run: %v", err)
		}
	})
	if td1.acked.Load() != 0 || len(msD.getCommits()) != 0 || len(msD.leases[rD].packs) != 0 {
		t.Fatalf("drainPaused shutdown side effects: ack=%d commits=%d packs=%d",
			td1.acked.Load(), len(msD.getCommits()), len(msD.leases[rD].packs))
	}
	// Fresh Runtime drains equal-commit_ts rows across two packs; duplicates r3-dup-x1 and r4-dup-x2
	// sit after the split and must not double book or replace r1/r2.
	rtD2, _, _ := newOfflineRuntime(t, msD, clock, func(c *Config) { c.maxPackBytes = drainPackCap })
	dt1 := on(t, rD, tick(1, eqTS))
	handleAll(rtD2, dt1)
	hD2 := rtD2.held(rD.LeaseID)
	hD2.mu.Lock()
	if !hD2.drainPaused || !hD2.cursor.IsZero() {
		t.Fatalf("rtD2 before pack 1: drainPaused=%v cursor=%v", hD2.drainPaused, hD2.cursor)
	}
	hD2.mu.Unlock()
	round(rtD2)
	if dt1.acked() != 1 {
		t.Fatalf("dt1 acked = %d, want 1", dt1.acked())
	}
	hD2.mu.Lock()
	if hD2.drainPaused || !hD2.cursor.IsZero() {
		t.Fatalf("rtD2 after pack 1: drainPaused=%v cursor=%v", hD2.drainPaused, hD2.cursor)
	}
	hD2.mu.Unlock()
	msD.mu.Lock()
	assertPacksWinners(t, "equal commit_ts pack 1", msD.leases[rD].packs, 1, map[string]string{"x1": "r1"})
	if msD.leases[rD].lease.Consumed != 10 {
		t.Fatalf("after pack 1 consumed = %d, want 10", msD.leases[rD].lease.Consumed)
	}
	msD.mu.Unlock()

	dt2 := on(t, rD, tick(2, eqTS.Add(time.Second)))
	handleAll(rtD2, dt2)
	round(rtD2)
	if dt2.acked() != 1 {
		t.Fatalf("dt2 acked = %d, want 1", dt2.acked())
	}
	hD2.mu.Lock()
	if hD2.drainPaused || !hD2.cursor.Equal(eqTS) {
		t.Fatalf("rtD2 after pack 2: drainPaused=%v cursor=%v (want %v)", hD2.drainPaused, hD2.cursor, eqTS)
	}
	hD2.mu.Unlock()
	msD.mu.Lock()
	assertPacksWinners(t, "equal commit_ts final", msD.leases[rD].packs, 2, map[string]string{"x1": "r1", "x2": "r2"})
	if msD.leases[rD].lease.Consumed != 30 {
		t.Fatalf("equal commit_ts consumed = %d, want 30", msD.leases[rD].lease.Consumed)
	}
	msD.mu.Unlock()

	dt3 := on(t, rD, tick(3, eqTS.Add(2*time.Second)))
	handleAll(rtD2, dt3)
	round(rtD2)
	if dt3.acked() != 1 || len(msD.leases[rD].packs) != 2 {
		t.Fatalf("post-drain tick: ack=%d packs=%d", dt3.acked(), len(msD.leases[rD].packs))
	}

	// stopAtGap quarantines only on local/allow-listed errors, not non-local.
	for _, tc := range []struct {
		name string
		err  error
		want bool
	}{
		{"local", store.LocalError{Err: errors.New("bad")}, true},
		{"non-local", status.Error(codes.Unavailable, "down"), false},
	} {
		msG := newMemStore()
		rG := store.LeaseRef{Workspace: "ws-sg", LeaseID: "L-sg-" + tc.name}
		msG.addLease(store.Lease{Ref: rG, State: "open", Allocation: 1000, Granted: 1000})
		msG.onCommit = func(ctx context.Context, reqs []store.CommitRequest) ([]store.CommitResult, time.Time, error, bool) {
			return nil, time.Time{}, tc.err, true
		}
		rtG, _, _ := newOfflineRuntime(t, msG, clock)
		handleAll(rtG, on(t, rG, settle(1, "a1", 10, 0)))
		hG := rtG.held(rG.LeaseID)
		hG.mu.Lock()
		if ok := rtG.stopAtGap(context.Background(), hG, 1); ok {
			t.Fatalf("stopAtGap succeeded on error")
		}
		if hG.quarantined != tc.want {
			t.Fatalf("stopAtGap %s quarantined = %v, want %v", tc.name, hG.quarantined, tc.want)
		}
		hG.mu.Unlock()
	}

	// Skipped persisted tick + recover() calling replay() alone (no drain on wasNil) + clean-member ack + next tick progress.
	msT := newMemStore()
	rT := store.LeaseRef{Workspace: "ws-tk", LeaseID: "L-tk"}
	msT.addLease(store.Lease{
		Ref: rT, State: "draining", Allocation: 1000, Granted: 1000, AppliedSeq: 1, LastTick: 5,
		FenceTime:   spanner.NullTime{Time: fence, Valid: true},
		BoundarySeq: spanner.NullInt64{Int64: 1, Valid: true},
	})
	msT.addDrain(rT, store.DrainRow{AuthorizationID: "z1", RecordID: "rz1", Kind: "refund", Estimate: 1, Money: []byte(`{}`), Cause: "c"})
	rtT, _, _ := newOfflineRuntime(t, msT, clock)
	tOldRec := tick(5, fence.Add(3*time.Second))
	tOldRec.Lease = rT.LeaseID
	dtOld := on(t, rT, tOldRec)
	hT := rtT.held(rT.LeaseID)
	hT.mu.Lock()
	hT.pending = append(hT.pending, &handled{d: dtOld, r: tOldRec, receivedAt: start})
	rtT.pendingCount.Add(1)
	rtT.pendingBytes.Add(int64(len(dtOld.data)))
	hT.oldestReceivedUnixNano.Store(start.UnixNano())
	hT.recovering = true
	hT.mu.Unlock()
	rtT.recover(context.Background(), hT)
	rtT.workers.Wait()
	msT.mu.Lock()
	if msT.readDrainCalls != 0 {
		t.Fatalf("recover on wasNil called ReadDrainSince %d times", msT.readDrainCalls)
	}
	msT.mu.Unlock()
	round(rtT) // clean member acks skipped tick
	if dtOld.acked() != 1 {
		t.Fatalf("skipped tick acked = %d, want 1", dtOld.acked())
	}
	dtNew := on(t, rT, tick(6, fence.Add(4*time.Second)))
	handleAll(rtT, dtNew)
	round(rtT)
	if dtNew.acked() != 1 {
		t.Fatal("next tick not acked")
	}
	msT.mu.Lock()
	if msT.readDrainCalls != 1 {
		t.Fatalf("readDrainCalls after next tick = %d, want 1", msT.readDrainCalls)
	}
	msT.mu.Unlock()
}
